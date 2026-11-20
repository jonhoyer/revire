"""
End-to-end tests for executing Python scripts, multi-file packages (`__main__.py`),
GitHub repositories, `-m` CLI modules, live NDJSON streaming, and incremental
content-addressed remote staging (`POST /stage`) over a real `ThreadingHTTPServer`.
"""
import io
import threading
import time
import zipfile
from unittest.mock import patch

import pytest

from revit_rpc import client as client_module, loading, run, run_module, server as server_module

_PORT = 9198


@pytest.fixture(scope="module", autouse=True)
def http_server():
    original_port = client_module.PORT
    client_module.PORT = _PORT
    t = threading.Thread(target=server_module._serve, args=("127.0.0.1", _PORT), daemon=True)
    t.start()
    time.sleep(0.3)
    try:
        yield
    finally:
        if server_module._httpd is not None:
            server_module._httpd.shutdown()
            server_module._httpd = None
        client_module.PORT = original_port


@pytest.fixture(autouse=True)
def _clean_state():
    loading.purge_user_modules()
    yield
    loading.purge_user_modules()


def test_run_executes_package_main_with_relative_imports_and_sys_argv(tmp_path):
    """Verify `run` executes a package's `__main__.py` with working relative/absolute imports and `sys.argv`."""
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
    assert run_module(str(pkg_dir)) == "1.0:40"


def test_run_resolves_site_packages_and_preserves_deps_across_calls(tmp_path):
    """Verify dependencies installed into `.revit-rpc/site-packages` survive user module purges,
    while edits to user package files hot-reload on the very next call.
    """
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
    """
    Verify remote mode (`remote=True`) stages project files and `--file` inputs via `POST /stage`:
      1. First run uploads all project files.
      2. Second run with no edits uploads 0 files (`files_b64 == {}`).
      3. Editing 1 file uploads only that 1 changed file!
    """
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

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"scale": 3}', encoding="utf-8")

    stage_payloads = []
    orig_handle_stage = server_module._handle_stage_request

    def spy_stage(payload):
        stage_payloads.append(payload)
        return orig_handle_stage(payload)

    monkeypatch.setattr(server_module, "_handle_stage_request", spy_stage)

    # 1. First remote call uploads all 4 project files + config.json
    res1 = run(str(project_dir), extra_files=[str(cfg_file)], remote=True, install_deps=False)
    assert res1 == "A:10:3"
    assert len(stage_payloads) == 1
    assert set(stage_payloads[0]["files_b64"].keys()) == {
        "pyproject.toml",
        "rpkg/__init__.py",
        "rpkg/mod_b.py",
        "rpkg/__main__.py",
    }

    # 2. Second remote call with no edits sends 0 files in `files_b64`!
    res2 = run(str(project_dir), extra_files=[str(cfg_file)], remote=True, install_deps=False)
    assert res2 == "A:10:3"
    assert len(stage_payloads) == 2
    assert stage_payloads[1]["files_b64"] == {}

    # 3. Edit only `rpkg/mod_b.py` -> next call uploads ONLY `rpkg/mod_b.py`!
    mod_b.write_text("VAL = 99\n", encoding="utf-8")
    res3 = run(str(project_dir), extra_files=[str(cfg_file)], remote=True, install_deps=False)
    assert res3 == "A:99:3"
    assert len(stage_payloads) == 3
    assert list(stage_payloads[2]["files_b64"].keys()) == ["rpkg/mod_b.py"]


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
        # 1. First --remote call builds wheelhouse zip, uploads to server cache, and imports cleanly
        assert run(str(script_file), remote=True) == "hello-from-remote-venv-fallback"
        assert install_mock.call_count == 1

        # 2. Second --remote call hits the remote server's content-addressed dep_hash cache (0 rebuilds!)
        assert run(str(script_file), remote=True) == "hello-from-remote-venv-fallback"
        assert install_mock.call_count == 1


