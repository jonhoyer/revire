"""
End-to-end tests for executing Python scripts, multi-file packages (`__main__.py`),
GitHub repositories, `-m` CLI modules, `run_module` disambiguation, live NDJSON streaming,
and incremental content-addressed remote staging (`POST /stage`) over a real hermetic `ThreadingHTTPServer`.
"""
import io
import os
import socket
import threading
import zipfile
from unittest.mock import patch

import pytest

from revit_rpc import client as client_module, loading, run, run_module, server as server_module


def _pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module", autouse=True)
def http_server(tmp_path_factory):
    cfg_dir = tmp_path_factory.mktemp("hermetic_rpc_cfg")
    cfg_path = cfg_dir / "config.json"
    prev_cfg_env = os.environ.get("REVIT_RPC_CONFIG_PATH")
    prev_bind_env = os.environ.get("REVIT_RPC_BIND_HOST")
    prev_host_env = os.environ.get("REVIT_RPC_HOST")
    prev_port_env = os.environ.get("REVIT_RPC_PORT")
    prev_tok_env = os.environ.get("REVIT_RPC_TOKEN")

    os.environ["REVIT_RPC_CONFIG_PATH"] = str(cfg_path)
    os.environ.pop("REVIT_RPC_BIND_HOST", None)
    os.environ.pop("REVIT_RPC_HOST", None)
    os.environ.pop("REVIT_RPC_PORT", None)
    os.environ.pop("REVIT_RPC_TOKEN", None)

    port = _pick_free_port()
    original_port = client_module.PORT
    original_host = client_module.HOST
    client_module.HOST = "127.0.0.1"
    client_module.PORT = port
    server_module._stop_server.clear()

    stop_evt = threading.Event()
    ready_evt = threading.Event()
    t = threading.Thread(
        target=server_module._serve,
        kwargs={
            "host": "127.0.0.1",
            "port": port,
            "auto_increment": True,
            "stop_event": stop_evt,
            "poll_interval": 0.05,
            "ready_event": ready_evt,
        },
        daemon=True,
    )
    t.start()
    assert ready_evt.wait(timeout=5.0)
    bound_port = server_module._active_port or port
    client_module.PORT = bound_port

    try:
        yield bound_port
    finally:
        stop_evt.set()
        t.join(timeout=2.0)
        client_module.PORT = original_port
        client_module.HOST = original_host
        for key, prev_val in (
            ("REVIT_RPC_CONFIG_PATH", prev_cfg_env),
            ("REVIT_RPC_BIND_HOST", prev_bind_env),
            ("REVIT_RPC_HOST", prev_host_env),
            ("REVIT_RPC_PORT", prev_port_env),
            ("REVIT_RPC_TOKEN", prev_tok_env),
        ):
            if prev_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev_val


@pytest.fixture(autouse=True)
def _clean_state():
    loading.purge_user_modules()
    yield
    loading.purge_user_modules()


def test_run_executes_package_main_with_relative_imports_and_sys_argv(tmp_path, monkeypatch):
    """Verify `run` and legacy `run_module('./pkg')` execute a package's `__main__.py`."""
    project_dir = tmp_path / "sample_project"
    pkg_dir = project_dir / "sample_pkg"
    pkg_dir.mkdir(parents=True)

    (project_dir / "pyproject.toml").write_text(
        '[project]\nname = "sample-pkg"\ndependencies = []\n',
        encoding="utf-8",
    )
    (pkg_dir / "__init__.py").write_text('PKG_VERSION = "1.0"\n', encoding="utf-8")
    (pkg_dir / "helpers.py").write_text(
        "def compute(x):\n    return x * 10\n",
        encoding="utf-8",
    )
    (pkg_dir / "__main__.py").write_text(
        "import argparse\n"
        "from . import helpers\n"
        "from sample_pkg import PKG_VERSION\n\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--factor', type=int, default=4)\n"
        "args = parser.parse_args()\n"
        "print('Running sample_pkg main')\n"
        "result = f'{PKG_VERSION}:{helpers.compute(args.factor)}'\n",
        encoding="utf-8",
    )

    out_buf = io.StringIO()
    with patch("sys.stdout", out_buf):
        res = run(str(project_dir), cli_args=["--factor", "7"])
    assert res == "1.0:70"
    assert "Running sample_pkg main" in out_buf.getvalue()

    # Explicit absolute path and `./` relative path continue to work via `run_module`
    assert run_module(str(pkg_dir)) == "1.0:40"
    monkeypatch.chdir(project_dir)
    assert run_module("./sample_pkg") == "1.0:40"


def test_run_module_treats_bare_dotted_name_as_module_independent_of_cwd(tmp_path, monkeypatch):
    """Verify `run_module('pytest')` dispatches `is_module=True` even when `./pytest` exists in `cwd` (Issue 7.2)."""
    decoy_dir = tmp_path / "pytest"
    decoy_dir.mkdir()
    (decoy_dir / "__main__.py").write_text("result = 'decoy_dir_should_not_run'\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    with patch.object(client_module, "run", return_value=0) as mock_run:
        assert run_module("pytest", cli_args=["-q"]) == 0
        mock_run.assert_called_once()
        assert mock_run.call_args.args[0] == "pytest"
        assert mock_run.call_args.kwargs["is_module"] is True

    with patch.object(client_module, "run", return_value="dir-ok") as mock_dir_run:
        assert run_module("./pytest") == "dir-ok"
        assert mock_dir_run.call_args.kwargs["is_module"] is False


def test_run_resolves_site_packages_and_preserves_deps_across_calls(tmp_path):
    """Verify dependencies installed into `.revit-rpc/site-packages` survive user module purges."""
    project_dir = tmp_path / "dep_project"
    pkg_dir = project_dir / "my_addon"
    pkg_dir.mkdir(parents=True)

    (project_dir / "pyproject.toml").write_text(
        '[project]\nname = "my-addon"\ndependencies = ["fake-third-party==1.0.0"]\n',
        encoding="utf-8",
    )

    site_pkgs = project_dir / ".revit-rpc" / "site-packages"
    site_pkgs.mkdir(parents=True)
    (site_pkgs / "fake_third_party.py").write_text(
        "LOAD_COUNT = 0\n\n"
        "def bump_dep():\n"
        "    global LOAD_COUNT\n"
        "    LOAD_COUNT += 1\n"
        "    return LOAD_COUNT\n",
        encoding="utf-8",
    )

    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    logic_file = pkg_dir / "logic.py"
    logic_file.write_text('LABEL = "v1"\n', encoding="utf-8")
    (pkg_dir / "__main__.py").write_text(
        "import fake_third_party\n"
        "from . import logic\n\n"
        "result = f'{logic.LABEL}:{fake_third_party.bump_dep()}'\n",
        encoding="utf-8",
    )

    with patch("revit_rpc.deps.ensure_dependencies", return_value=str(site_pkgs)):
        assert run(str(project_dir)) == "v1:1"
        logic_file.write_text('LABEL = "v2"\n', encoding="utf-8")
        assert run(str(project_dir)) == "v2:2"


def test_run_named_cli_module_with_system_exit(tmp_path):
    """Verify `run(..., is_module=True)` executes a named module via `runpy.run_module` and returns its exit code."""
    project_dir = tmp_path / "cli_proj"
    pkg_dir = project_dir / "custom_runner"
    pkg_dir.mkdir(parents=True)
    (project_dir / "pyproject.toml").write_text('[project]\nname = "custom-runner"\n', encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    target_file = project_dir / "target_item.txt"
    target_file.write_text("hello", encoding="utf-8")
    (pkg_dir / "__main__.py").write_text(
        "import sys\n"
        "print('Args:', sys.argv[1:])\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    buf = io.StringIO()
    with patch("sys.stdout", buf):
        exit_code = run(
            "custom_runner",
            cli_args=[str(target_file), "--flag"],
            install_deps=False,
            is_module=True,
        )

    assert exit_code == 0
    assert "--flag" in buf.getvalue()


def test_remote_incremental_delta_sync_and_extra_files(tmp_path, monkeypatch):
    """Verify remote mode (`remote=True`) stages project files and `--file` inputs via `POST /stage`."""
    server_cache = tmp_path / "server_cache"
    monkeypatch.setenv("REVIT_RPC_CACHE_DIR", str(server_cache))

    project_dir = tmp_path / "remote_proj"
    pkg_dir = project_dir / "rpkg"
    pkg_dir.mkdir(parents=True)
    (project_dir / "pyproject.toml").write_text('[project]\nname = "rpkg"\n', encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("CONST = 'A'\n", encoding="utf-8")
    mod_b = pkg_dir / "mod_b.py"
    mod_b.write_text("VAL = 10\n", encoding="utf-8")
    (pkg_dir / "__main__.py").write_text(
        "import json\n"
        "from rpkg import CONST\n"
        "from . import mod_b\n"
        "with open(files['config.json'], 'r', encoding='utf-8') as f:\n"
        "    cfg = json.load(f)\n"
        "result = f\"{CONST}:{mod_b.VAL}:{cfg['scale']}\"\n",
        encoding="utf-8",
    )

    # Secret files in project_dir must NEVER be staged, while explicit extra_files outside project_dir ARE staged
    (project_dir / ".env").write_text("SECRET_KEY=do_not_upload\n", encoding="utf-8")
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"scale": 3}', encoding="utf-8")

    stage_payloads = []
    orig_handle_stage = server_module._handle_stage_request

    def spy_stage(payload):
        stage_payloads.append(payload)
        return orig_handle_stage(payload)

    monkeypatch.setattr(server_module, "_handle_stage_request", spy_stage)

    res1 = run(str(project_dir), extra_files=[str(cfg_file)], remote=True, install_deps=False)
    assert res1 == "A:10:3"
    assert len(stage_payloads) == 1
    assert set(stage_payloads[0]["files_b64"].keys()) == {
        "pyproject.toml",
        "rpkg/__init__.py",
        "rpkg/mod_b.py",
        "rpkg/__main__.py",
    }
    assert ".env" not in stage_payloads[0]["manifest"]
    assert list(stage_payloads[0]["extra_files"].keys()) == ["config.json"]

    res2 = run(str(project_dir), extra_files=[str(cfg_file)], remote=True, install_deps=False)
    assert res2 == "A:10:3"
    assert len(stage_payloads) == 2
    assert stage_payloads[1]["files_b64"] == {}

    mod_b.write_text("VAL = 99\n", encoding="utf-8")
    res3 = run(str(project_dir), extra_files=[str(cfg_file)], remote=True, install_deps=False)
    assert res3 == "A:99:3"
    assert len(stage_payloads) == 3
    assert list(stage_payloads[2]["files_b64"].keys()) == ["rpkg/mod_b.py"]


def test_stage_remote_target_rejects_unlisted_retry_paths_and_rechecks_link_containment(tmp_path, monkeypatch):
    """
    Exercise Issue 4.2 `/stage` `cache_miss` protections:
      1. Rejects a `missing_files` entry not in `manifest` (e.g. `../../.env` or `.env`).
      2. Rejects a `missing_extra_files` entry not in `extra_files_map`.
      3. Rechecks `is_within_project_root` on retry so a manifest entry whose link target changes
         outside `project_root` before retry is refused without reading the external file.
    """
    proj = tmp_path / "stage_sec_proj"
    proj.mkdir()
    mod_file = proj / "worker.py"
    mod_file.write_text("X = 1\n", encoding="utf-8")
    secret_outside = tmp_path / "outside_secret.txt"
    secret_outside.write_text("TOP_SECRET", encoding="utf-8")

    # Seed remote_state so initial `files_b64` is empty and file reads happen only on `cache_miss` retry
    from revit_wire import compute_project_manifest

    manifest = compute_project_manifest(str(proj))
    base_url, _ = client_module._resolve_endpoint()
    client_module._save_remote_state(str(proj), base_url, {"manifest": manifest, "dep_hash": None, "extra_files": {}})

    # 1. Malicious server asks for `../../outside_secret.txt`
    with patch.object(
        client_module,
        "_post",
        return_value={"status": "cache_miss", "missing_files": ["../../outside_secret.txt"], "need_deps": False},
    ):
        with pytest.raises(RuntimeError, match="outside manifest"):
            client_module.stage_remote_target(str(proj))

    # 2. Malicious server asks for unknown extra file
    with patch.object(
        client_module,
        "_post",
        return_value={"status": "cache_miss", "missing_files": [], "missing_extra_files": ["id_rsa"]},
    ):
        with pytest.raises(RuntimeError, match="unknown extra file"):
            client_module.stage_remote_target(str(proj))

    # 3. Manifest entry `"worker.py"` resolves outside `project_root` on retry (link target swapped after manifest scan)
    orig_within = client_module.is_within_project_root

    def swapped_link_check(root, cand):
        if os.path.basename(cand) == "worker.py":
            return False
        return orig_within(root, cand)

    with patch.object(
        client_module,
        "_post",
        return_value={"status": "cache_miss", "missing_files": ["worker.py"], "need_deps": False},
    ), patch.object(client_module, "is_within_project_root", side_effect=swapped_link_check):
        with pytest.raises(RuntimeError, match="outside project root on retry"):
            client_module.stage_remote_target(str(proj))


def test_run_github_repo_url_in_revit_rpc(tmp_path, monkeypatch):
    """Verify `run('https://github.com/owner/repo', cli_args=[...])` downloads, caches, and executes in Revit."""
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path / "wire_cache"))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("owner-gh_pkg-1234567/gh_pkg/__init__.py", "")
        zf.writestr(
            "owner-gh_pkg-1234567/gh_pkg/__main__.py",
            "import sys\nresult = {'from_gh': True, 'argv': sys.argv[1:]}\n",
        )
    zip_bytes = buf.getvalue()

    with patch("revit_wire.packaging.resolve_github_commit_sha", return_value="1234567890abcdef"), patch(
        "revit_wire.packaging.fetch_github_repo_zip", return_value=zip_bytes
    ):
        res = run("https://github.com/owner/gh_pkg", cli_args=["--check", "walls"], install_deps=False)
        assert res == {"from_gh": True, "argv": ["--check", "walls"]}


def test_remote_falls_back_to_venv_pypi_packages_when_no_pyproject(tmp_path, monkeypatch):
    """Verify `--remote` scans `.venv` PyPI packages and stages them onto the remote server when no pyproject.toml/requirements.txt exists."""
    monkeypatch.setenv("REVIT_RPC_CACHE_DIR", str(tmp_path / "remote_server_cache"))
    monkeypatch.setenv("REVIT_WIRE_CACHE_DIR", str(tmp_path / "local_wire_cache"))

    script_dir = tmp_path / "ad_hoc_scripts"
    script_dir.mkdir()
    script_file = script_dir / "export_data.py"
    script_file.write_text(
        "import fake_venv_pkg\nresult = fake_venv_pkg.GREETING\n",
        encoding="utf-8",
    )

    def fake_wheelhouse_install(deps, target_dir, server_py_ver="3.11", server_platform="win_amd64", skip_unavailable=False):
        assert skip_unavailable is True
        assert deps == ["fake-venv-pkg"]
        with open(f"{target_dir}/fake_venv_pkg.py", "w", encoding="utf-8") as fh:
            fh.write("GREETING = 'hello-from-remote-venv-fallback'\n")

    with patch("revit_rpc.deps.discover_venv_pypi_packages", return_value=["fake-venv-pkg"]), patch(
        "revit_wire.packaging.run_wheelhouse_install", side_effect=fake_wheelhouse_install
    ) as install_mock:
        assert run(str(script_file), remote=True) == "hello-from-remote-venv-fallback"
        assert install_mock.call_count == 1

        assert run(str(script_file), remote=True) == "hello-from-remote-venv-fallback"
        assert install_mock.call_count == 1
