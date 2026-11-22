import io
import zipfile
from unittest.mock import patch

import pytest

from revit_wire import (
    RemoteRevitError,
    build_pip_install_cmd,
    compute_deps_hash,
    compute_manifest_hash,
    compute_project_manifest,
    discover_package_entry,
    discover_project_dependencies,
    discover_venv_pypi_packages,
    ensure_cached_wheelhouse_zip,
    fetch_and_cache_github_repo,
    make_error_response,
    make_success_response,
    parse_github_url,
    parse_pyproject,
    parse_requirements_txt,
    raise_for_error_envelope,
    resolve_da_script,
    resolve_target,
    validate_json_result,
)


def test_protocol_envelope_and_json_guard():
    env = make_success_response({"count": 3}, stdout="hi\n", warning="heads up")
    assert env["status"] == "success"
    assert env["result"] == {"count": 3}
    assert env["warning"] == "heads up"

    class FakeRevitElement:
        pass

    with pytest.raises(TypeError, match="not JSON-serialisable"):
        validate_json_result(FakeRevitElement())

    err_env = make_error_response(ValueError("bad value"), stdout="out")
    assert err_env["status"] == "error"
    assert err_env["error_type"] == "ValueError"
    with pytest.raises(RemoteRevitError) as exc_info:
        raise_for_error_envelope(err_env)
    assert exc_info.value.error_type == "ValueError"


def test_parse_pyproject_and_requirements_filters_internal_packages(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "demo-pkg"\ndependencies = [\n'
        '  "revit-rpc>=0.1.0",\n  "revit-wire",\n  "revit-da-runner",\n  "numpy>=1.26",\n]\n',
        encoding="utf-8",
    )
    req = tmp_path / "requirements.txt"
    req.write_text("# comment\npandas>=2.0 # inline\nrevit-rpc\n--index-url https://pypi.org/simple\n", encoding="utf-8")

    name, deps = parse_pyproject(str(pyproject))
    assert name == "demo-pkg"
    assert deps == ["numpy>=1.26"]
    assert parse_requirements_txt(req.read_text(encoding="utf-8")) == ["pandas>=2.0"]
    assert discover_project_dependencies(str(tmp_path)) == ["numpy>=1.26", "pandas>=2.0"]


def test_manifest_changes_immediately_when_file_is_edited(tmp_path):
    pkg = tmp_path / "my_pkg"
    pkg.mkdir()
    f1 = pkg / "__init__.py"
    f2 = pkg / "checks.py"
    f1.write_text("X = 1\n", encoding="utf-8")
    f2.write_text("def check():\n    return True\n", encoding="utf-8")

    # Ignored directories/files should not appear in manifest
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "checks.cpython-311.pyc").write_bytes(b"123")

    m1 = compute_project_manifest(str(tmp_path))
    assert set(m1.keys()) == {"my_pkg/__init__.py", "my_pkg/checks.py"}
    h1 = compute_manifest_hash(m1)

    # Editing a single character changes that file's hash and the manifest hash
    f2.write_text("def check():\n    return False\n", encoding="utf-8")
    m2 = compute_project_manifest(str(tmp_path))
    assert m2["my_pkg/__init__.py"] == m1["my_pkg/__init__.py"]
    assert m2["my_pkg/checks.py"] != m1["my_pkg/checks.py"]
    assert compute_manifest_hash(m2) != h1


def test_github_url_parsing_and_commit_sha_caching(tmp_path):
    owner, repo, ref, sub, is_blob = parse_github_url("https://github.com/acme/revit-checks/tree/main/src/checks")
    assert (owner, repo, ref, sub, is_blob) == ("acme", "revit-checks", "main", "src/checks", False)

    # Build a synthetic GitHub zipball with a top-level prefix folder
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("acme-revit-checks-abcdef1/pyproject.toml", '[project]\nname = "checks"\ndependencies = ["rich"]\n')
        zf.writestr("acme-revit-checks-abcdef1/checks/__init__.py", "VAL = 99\n")
        zf.writestr("acme-revit-checks-abcdef1/checks/__main__.py", "from . import VAL\nresult = VAL\n")
    zip_bytes = buf.getvalue()

    download_calls = []

    def fake_fetch_zip(owner, repo, ref=None, github_token=None):
        download_calls.append((owner, repo, ref))
        return zip_bytes

    with patch("revit_wire.packaging.resolve_github_commit_sha", return_value="abcdef1234567890"), patch(
        "revit_wire.packaging.fetch_github_repo_zip", side_effect=fake_fetch_zip
    ):
        # First call downloads & extracts
        resolved1 = resolve_target("https://github.com/acme/revit-checks", cache_root=str(tmp_path))
        assert len(download_calls) == 1
        assert resolved1.is_github is True
        assert resolved1.dependencies == ["rich"]
        assert resolved1.entry_file.endswith("__main__.py")

        # Second call with same commit SHA hits local cache — zero network download!
        resolved2 = resolve_target("https://github.com/acme/revit-checks", cache_root=str(tmp_path))
        assert len(download_calls) == 1
        assert resolved2.entry_file == resolved1.entry_file


def test_resolve_da_script_preserves_package_imports_and_sys_argv(tmp_path):
    pkg = tmp_path / "sample_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("PREFIX = 'REV'\n", encoding="utf-8")
    (pkg / "helper.py").write_text("def double(v):\n    return v * 2\n", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import sys\n"
        "from sample_pkg import PREFIX\n"
        "from . import helper\n"
        "result = f'{PREFIX}:{helper.double(int(sys.argv[1]))}'\n",
        encoding="utf-8",
    )

    script_bytes, _ = resolve_da_script(str(pkg), cli_args=["21"])
    run_dir = tmp_path / "da_work"
    run_dir.mkdir()

    import os
    old_cwd = os.getcwd()
    try:
        os.chdir(run_dir)
        ns = {"__name__": "__main__"}
        exec(compile(script_bytes.decode("utf-8"), "script.py", "exec"), ns)
        assert ns["result"] == "REV:42"
    finally:
        os.chdir(old_cwd)


def test_uv_pip_fallback_and_wheelhouse_zip_caching(tmp_path):
    cmd = build_pip_install_cmd(["pydantic>=2.0"], "/tmp/out", "3.11", "win_amd64", use_uv=True)
    assert cmd[1:3] == ["pip", "install"]
    assert "--python-version" in cmd
    assert "x86_64-pc-windows-msvc" in cmd

    install_calls = []

    def fake_install(deps, target_dir, py_ver="3.11", plat="win_amd64"):
        install_calls.append(deps)
        with open(f"{target_dir}/dummy_mod.py", "w", encoding="utf-8") as fh:
            fh.write("OK = True\n")

    with patch("revit_wire.packaging.run_wheelhouse_install", side_effect=fake_install):
        h1, z1, p1 = ensure_cached_wheelhouse_zip(["dummy==1.0"], cache_root=str(tmp_path))
        assert len(install_calls) == 1
        assert len(z1) > 0

        # Second call reuses the cached zip on disk without invoking pip again
        h2, z2, p2 = ensure_cached_wheelhouse_zip(["dummy==1.0"], cache_root=str(tmp_path))
        assert len(install_calls) == 1
        assert h1 == h2
        assert z1 == z2


def test_github_token_fallback_to_gh_cli(monkeypatch):
    from types import SimpleNamespace
    from revit_wire.packaging import _resolve_github_token

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    fake_proc = SimpleNamespace(returncode=0, stdout="gho_cli_token_123\n")
    with patch("revit_wire.packaging.subprocess.run", return_value=fake_proc) as run_mock:
        assert _resolve_github_token() == "gho_cli_token_123"
        run_mock.assert_called_once()

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_env_token_456")
    assert _resolve_github_token() == "ghp_env_token_456"
    assert _resolve_github_token("ghp_explicit_789") == "ghp_explicit_789"


def test_github_slashed_branch_name_resolution(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("acme-checks-proj-deadbeef/subpkg/__main__.py", "result = 'tower-a'\n")
    zip_bytes = buf.getvalue()

    def fake_resolve_sha(owner, repo, ref=None, github_token=None):
        return "deadbeef1234" if ref == "proj/tower-a" else None

    with patch("revit_wire.packaging.resolve_github_commit_sha", side_effect=fake_resolve_sha), patch(
        "revit_wire.packaging.fetch_github_repo_zip", return_value=zip_bytes
    ) as fetch_mock:
        resolved = resolve_target(
            "https://github.com/acme/revit-checks-projects/tree/proj/tower-a/subpkg",
            cache_root=str(tmp_path),
        )
        assert resolved.entry_file.endswith("__main__.py")
        fetch_mock.assert_called_once()
        assert fetch_mock.call_args.kwargs["ref"] == "deadbeef1234"


def test_discover_venv_pypi_packages_filters_local_and_internal_packages(tmp_path, monkeypatch):
    site_dir = tmp_path / "site-packages"
    site_dir.mkdir()

    def write_dist(folder_name, pkg_name, version="1.0.0", direct_url=None):
        dist = site_dir / f"{folder_name}-{version}.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n",
            encoding="utf-8",
        )
        if direct_url is not None:
            import json
            (dist / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")

    write_dist("openpyxl", "openpyxl", "3.1.5")
    write_dist("pillow", "Pillow", "12.3.0")
    write_dist("pip", "pip", "25.1.1")
    write_dist("setuptools", "setuptools", "80.0.0")
    write_dist("revit_rpc", "revit-rpc", "0.2.0")
    write_dist(
        "revit_group_editor",
        "revit_group_editor",
        "0.1.0",
        direct_url={"url": "file:///C:/local/revit_group_editor", "dir_info": {"editable": True}},
    )

    discovered = discover_venv_pypi_packages(site_dirs=[str(site_dir)])
    assert discovered == ["openpyxl", "Pillow"]

    # Outside a virtual environment (`sys.prefix == sys.base_prefix`), auto-discovery returns `[]`
    monkeypatch.setattr("sys.prefix", "/usr")
    monkeypatch.setattr("sys.base_prefix", "/usr")
    assert discover_venv_pypi_packages() == []


def test_run_wheelhouse_install_skip_unavailable_retries_without_sdist_only_pkg(tmp_path, capsys):
    from types import SimpleNamespace
    from revit_wire.packaging import run_wheelhouse_install

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "sdist-only-tool" in cmd:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="ERROR: No matching distribution found for sdist-only-tool\n",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch("revit_wire.packaging.subprocess.run", side_effect=fake_run):
        run_wheelhouse_install(
            ["openpyxl", "sdist-only-tool", "pillow"],
            str(tmp_path / "wheelhouse"),
            server_py_ver="3.11",
            server_platform="win_amd64",
            skip_unavailable=True,
        )

    assert len(calls) == 2
    assert "sdist-only-tool" in calls[0]
    assert "sdist-only-tool" not in calls[1]
    assert "openpyxl" in calls[1] and "pillow" in calls[1]
    err = capsys.readouterr().err
    assert "Skipping package 'sdist-only-tool'" in err


def test_safe_extract_zip_blocks_zip_slip_traversal(tmp_path):
    from revit_wire import safe_extract_zip

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("../../escaped.py", "Evil = True\n")

    with zipfile.ZipFile(io.BytesIO(buf.getvalue()), "r") as zf:
        with pytest.raises(ValueError, match="Unsafe path"):
            safe_extract_zip(zf, str(tmp_path / "target"))
    assert not (tmp_path.parent / "escaped.py").exists()




