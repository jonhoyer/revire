import io
import os
import subprocess
import sys
import zipfile
from types import SimpleNamespace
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
    normalize_dependency_list,
    parse_github_url,
    parse_pyproject,
    parse_requirements_txt,
    raise_for_error_envelope,
    resolve_da_script,
    resolve_target,
    safe_extract_zip,
    split_bare_comma_shorthand,
    validate_json_result,
    zip_project_directory,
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


def test_dependency_comma_shorthand_and_complex_pep508_preservation(tmp_path):
    """Verify bare comma shorthand vs PEP 508 extras, ranges, quoted markers, and direct URLs (Issue 7.1)."""
    assert split_bare_comma_shorthand("openpyxl, pillow , shapely") == ["openpyxl", "pillow", "shapely"]

    complex_specs = [
        "pydantic[email,dotenv]>=2.0,<3.0",
        'requests>=2.28; python_version >= "3.10" and extra == "a,b"',
        "custom-pkg @ https://example.com/wheels/custom_pkg-1.0,rc1-py3-none-any.whl",
    ]
    for spec in complex_specs:
        assert split_bare_comma_shorthand(spec) == [spec]

    assert normalize_dependency_list("openpyxl,pillow") == ["openpyxl", "pillow"]
    assert normalize_dependency_list(complex_specs) == complex_specs

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\nname = 'spec-test'\ndependencies = [\n"
        '  "pydantic[email,dotenv]>=2.0,<3.0",\n'
        "  'requests>=2.28; python_version >= \"3.10\" and extra == \"a,b\"',\n"
        '  "custom-pkg @ https://example.com/wheels/custom_pkg-1.0,rc1-py3-none-any.whl",\n'
        "]\n",
        encoding="utf-8",
    )
    assert discover_project_dependencies(str(tmp_path)) == complex_specs


def test_manifest_changes_immediately_when_file_is_edited(tmp_path):
    pkg = tmp_path / "my_pkg"
    pkg.mkdir()
    f1 = pkg / "__init__.py"
    f2 = pkg / "checks.py"
    f1.write_text("X = 1\n", encoding="utf-8")
    f2.write_text("def check():\n    return True\n", encoding="utf-8")

    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "checks.cpython-311.pyc").write_bytes(b"123")

    m1 = compute_project_manifest(str(tmp_path))
    assert set(m1.keys()) == {"my_pkg/__init__.py", "my_pkg/checks.py"}
    h1 = compute_manifest_hash(m1)

    f2.write_text("def check():\n    return False\n", encoding="utf-8")
    m2 = compute_project_manifest(str(tmp_path))
    assert m2["my_pkg/__init__.py"] == m1["my_pkg/__init__.py"]
    assert m2["my_pkg/checks.py"] != m1["my_pkg/checks.py"]
    assert compute_manifest_hash(m2) != h1


def test_secret_exclusions_and_symlink_junction_containment(tmp_path, capsys):
    """
    Compare DA zip archive members against RPC manifest for a project containing ordinary sources,
    `.env.example`, local credentials/keys, a file symlink, and a directory junction outside the root (Issue 4.1).
    """
    outside_dir = tmp_path / "outside_secrets"
    outside_dir.mkdir()
    outside_file = outside_dir / "leak.py"
    outside_file.write_text("OUTSIDE_SECRET = 'never_read_me'\n", encoding="utf-8")

    proj = tmp_path / "project_root"
    pkg = proj / "app"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("V = 1\n", encoding="utf-8")
    (pkg / "__main__.py").write_text("result = 1\n", encoding="utf-8")
    (proj / ".env.example").write_text("APS_CLIENT_ID=\n", encoding="utf-8")

    # Secret files & credential directories that MUST be excluded
    (proj / ".env").write_text("APS_CLIENT_SECRET=live_secret\n", encoding="utf-8")
    (proj / ".env.production").write_text("PROD_TOKEN=live_prod\n", encoding="utf-8")
    (proj / "credentials.json").write_text('{"key": "secret"}', encoding="utf-8")
    (proj / "local.settings.json").write_text('{"Values": {}}', encoding="utf-8")
    (proj / "appsettings.local.json").write_text('{"secret": 1}', encoding="utf-8")
    (proj / "token_cache_abcdef123456.json").write_text('{"refresh_token": "tok"}', encoding="utf-8")
    (proj / "signing.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    aws_dir = proj / ".aws"
    aws_dir.mkdir()
    (aws_dir / "credentials").write_text("[default]\naws_secret_access_key = xxx\n", encoding="utf-8")

    # Create a directory junction (Windows) or directory symlink (POSIX) pointing outside `proj`
    junction_path = proj / "linked_outside_dir"
    if sys.platform == "win32":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_path), str(outside_dir)],
            check=True,
            capture_output=True,
        )
    else:
        os.symlink(str(outside_dir), str(junction_path), target_is_directory=True)

    # Create a file symlink pointing outside `proj` (when OS privileges allow; otherwise verify via realpath hook)
    file_link = proj / "linked_leak.py"
    created_file_symlink = False
    try:
        os.symlink(str(outside_file), str(file_link))
        created_file_symlink = True
    except OSError:
        file_link.write_text("PLACEHOLDER\n", encoding="utf-8")

    orig_realpath = os.path.realpath

    def fake_realpath(p):
        if not created_file_symlink and os.path.normcase(os.path.abspath(p)) == os.path.normcase(str(file_link)):
            return orig_realpath(str(outside_file))
        return orig_realpath(p)

    try:
        with patch("os.path.realpath", side_effect=fake_realpath):
            manifest = compute_project_manifest(str(proj))
            err_manifest = capsys.readouterr().err

            zip_bytes = zip_project_directory(str(proj))
            err_zip = capsys.readouterr().err

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            zip_members = set(zf.namelist())

        expected_members = {".env.example", "app/__init__.py", "app/__main__.py"}
        assert set(manifest.keys()) == expected_members
        assert zip_members == expected_members

        # Single-line warning printed to stderr naming skipped secret & external paths
        assert err_manifest.strip().count("\n") == 0
        assert ".env" in err_manifest
        assert "credentials.json" in err_manifest
        assert ".aws/" in err_manifest
        assert "linked_outside_dir/ (outside project root)" in err_manifest
        assert "linked_leak.py (outside project root)" in err_manifest
        assert err_zip.strip().count("\n") == 0
    finally:
        if junction_path.exists() or os.path.islink(junction_path):
            if sys.platform == "win32":
                subprocess.run(["cmd", "/c", "rmdir", str(junction_path)], capture_output=True)
            else:
                os.unlink(junction_path)


def test_github_url_parsing_and_commit_sha_caching(tmp_path):
    owner, repo, ref, sub, is_blob = parse_github_url("https://github.com/acme/revit-checks/tree/main/src/checks")
    assert (owner, repo, ref, sub, is_blob) == ("acme", "revit-checks", "main", "src/checks", False)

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
        resolved1 = resolve_target("https://github.com/acme/revit-checks", cache_root=str(tmp_path))
        assert len(download_calls) == 1
        assert resolved1.is_github is True
        assert resolved1.dependencies == ["rich"]
        assert resolved1.entry_file.endswith("__main__.py")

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

    old_cwd = os.getcwd()
    try:
        os.chdir(run_dir)
        ns = {"__name__": "__main__"}
        exec(compile(script_bytes.decode("utf-8"), "script.py", "exec"), ns)
        assert ns["result"] == "REV:42"
    finally:
        os.chdir(old_cwd)


def test_resolve_da_script_inline_division_and_missing_paths():
    """
    Verify Issue 7.5:
      - `'21 / 2'` is recognized as an inline Python expression and evaluates to `10.5`.
      - `'missing.py'`, `'scripts/count_walls.py'`, and `'./missing_dir'` fail clearly with `FileNotFoundError`.
    """
    script_bytes, deps = resolve_da_script("21 / 2")
    assert deps == []
    ns = {"__name__": "__main__"}
    exec(compile(script_bytes.decode("utf-8"), "script.py", "exec"), ns)
    assert ns["result"] == 10.5

    for bad_target in ("missing.py", "scripts/count_walls.py", "./missing_dir"):
        with pytest.raises(FileNotFoundError):
            resolve_da_script(bad_target)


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

        h2, z2, p2 = ensure_cached_wheelhouse_zip(["dummy==1.0"], cache_root=str(tmp_path))
        assert len(install_calls) == 1
        assert h1 == h2
        assert z1 == z2


def test_github_token_keyring_order_and_fallback_to_gh_cli(monkeypatch):
    """Verify `_resolve_github_token` is hermetic (mocked keyring) and checks services in exact order."""
    from revit_wire.packaging import _resolve_github_token

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    queried_services = []
    fake_kr_module = SimpleNamespace(
        get_password=lambda svc, key: (queried_services.append((svc, key)) or None)
    )

    fake_proc = SimpleNamespace(returncode=0, stdout="gho_cli_token_123\n")
    with patch.dict(sys.modules, {"keyring": fake_kr_module}), patch(
        "revit_wire.packaging.subprocess.run", return_value=fake_proc
    ) as run_mock:
        assert _resolve_github_token() == "gho_cli_token_123"
        run_mock.assert_called_once()
        assert queried_services == [
            ("revire", "GITHUB_TOKEN"),
            ("revit-rpc", "GITHUB_TOKEN"),
            ("revit-da-runner", "GITHUB_TOKEN"),
        ]

    # When `revit-rpc` holds a token, it returns without calling `gh` subprocess
    fake_kr_hit = SimpleNamespace(
        get_password=lambda svc, key: "ghp_from_rpc_kr" if svc == "revit-rpc" else None
    )
    with patch.dict(sys.modules, {"keyring": fake_kr_hit}), patch(
        "revit_wire.packaging.subprocess.run"
    ) as no_gh_mock:
        assert _resolve_github_token() == "ghp_from_rpc_kr"
        no_gh_mock.assert_not_called()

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
    import json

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

    monkeypatch.setattr("sys.prefix", "/usr")
    monkeypatch.setattr("sys.base_prefix", "/usr")
    assert discover_venv_pypi_packages() == []


def test_run_wheelhouse_install_skip_unavailable_retries_without_sdist_only_pkg(tmp_path, capsys):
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
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("../../escaped.py", "Evil = True\n")

    with zipfile.ZipFile(io.BytesIO(buf.getvalue()), "r") as zf:
        with pytest.raises(ValueError, match="Unsafe path"):
            safe_extract_zip(zf, str(tmp_path / "target"))
    assert not (tmp_path.parent / "escaped.py").exists()


def test_typed_protocol_errors_and_extended_success_metadata():
    from revit_wire import (
        AmbiguousSessionError,
        PolicyViolationError,
        RevitUIBusyError,
        SessionNotFoundError,
        SignatureVerificationError,
    )

    env = make_success_response(
        {"tagged": 12},
        committed=True,
        rolled_back_by_safeguard=False,
        changes={"added": 12, "modified": 0, "deleted": 0},
        warnings=[{"description": "Highlighted tags overlap.", "element_ids": [101, 102]}],
        session={"machine": "PC-14", "document": "School.rvt"},
    )
    assert env["committed"] is True
    assert env["rolled_back_by_safeguard"] is False
    assert env["changes"]["added"] == 12
    assert env["warnings"][0]["element_ids"] == [101, 102]
    assert env["session"]["machine"] == "PC-14"

    for err_cls in (RevitUIBusyError, PolicyViolationError, SignatureVerificationError, SessionNotFoundError):
        e_env = make_error_response(err_cls("specific problem"))
        with pytest.raises(err_cls) as exc_info:
            raise_for_error_envelope(e_env)
        assert isinstance(exc_info.value, RemoteRevitError)
        assert "specific problem" in str(exc_info.value)

    cands = [{"machine": "PC-1", "client_ip": "10.0.0.1"}, {"machine": "PC-2", "client_ip": "10.0.0.2"}]
    amb_env = make_error_response(AmbiguousSessionError("Multiple machines connected", candidates=cands))
    assert amb_env["candidates"] == cands
    with pytest.raises(AmbiguousSessionError) as amb_exc:
        raise_for_error_envelope(amb_env)
    assert amb_exc.value.candidates == cands


def test_forgejo_url_parsing_slashed_branch_and_commit_caching(tmp_path, monkeypatch):
    from revit_wire import is_forgejo_url, parse_forgejo_url

    monkeypatch.setenv("REVIT_WIRE_FORGEJO_HOSTS", "forgejo.office.internal:3000")
    assert is_forgejo_url("http://forgejo.office.internal:3000/bim/ki-skripte")
    assert is_forgejo_url("https://git.other.org/bim/tools/src/tag/v0.2.0/skripte/tueren")
    assert not is_forgejo_url("https://github.com/acme/repo/tree/main")

    origin, owner, repo, ref, sub, is_blob = parse_forgejo_url(
        "http://forgejo.office.internal:3000/bim/ki-skripte/src/branch/feat/doors/skripte/check"
    )
    assert (origin, owner, repo, ref, sub, is_blob) == (
        "http://forgejo.office.internal:3000",
        "bim",
        "ki-skripte",
        "feat",
        "doors/skripte/check",
        False,
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ki-skripte/skripte/check/__main__.py", "result = 'doors-ok'\n")
    zip_bytes = buf.getvalue()

    downloads = []

    def fake_sha(base_origin, o, r, ref=None, forgejo_token=None):
        return "cafebabe9988" if ref == "feat/doors" else None

    def fake_zip(base_origin, o, r, ref=None, forgejo_token=None):
        downloads.append((base_origin, o, r, ref))
        return zip_bytes

    with patch("revit_wire.packaging.resolve_forgejo_commit_sha", side_effect=fake_sha), patch(
        "revit_wire.packaging.fetch_forgejo_repo_zip", side_effect=fake_zip
    ):
        r1 = resolve_target(
            "http://forgejo.office.internal:3000/bim/ki-skripte/src/branch/feat/doors/skripte/check",
            cache_root=str(tmp_path),
        )
        assert r1.is_github is True
        assert r1.entry_file.endswith("__main__.py")
        assert len(downloads) == 1
        assert downloads[0][3] == "cafebabe9988"

        # Second resolution hits commit-SHA cache with 0 network downloads
        r2 = resolve_target(
            "http://forgejo.office.internal:3000/bim/ki-skripte/src/branch/feat/doors/skripte/check",
            cache_root=str(tmp_path),
        )
        assert len(downloads) == 1
        assert r2.entry_file == r1.entry_file


def test_requirements_lock_hashing_require_hashes_flags_and_bundle_sha(tmp_path):
    from revit_wire import discover_project_lockfile, ensure_cached_wheelhouse_bundle

    proj = tmp_path / "locked_proj"
    proj.mkdir()
    lock = proj / "requirements.lock"
    lock.write_text(
        "# generated by uv pip compile\n"
        "six==1.17.0 \\\n"
        "    --hash=sha256:4721f391ed90541fddacab5acf947aa0d3dc7d27b3e1e8eda2be8970586c3274\n",
        encoding="utf-8",
    )

    assert discover_project_lockfile(str(proj)) == str(lock)
    assert discover_project_dependencies(str(proj)) == ["six==1.17.0"]

    h_before = compute_deps_hash(["six==1.17.0"], "3.13", "win_amd64", lockfile_path=str(lock))

    # Changing a hash in requirements.lock MUST change dep_hash even if spec string is unchanged
    lock.write_text(
        "six==1.17.0 \\\n"
        "    --hash=sha256:0000000000000000000000000000000000000000000000000000000000000000\n",
        encoding="utf-8",
    )
    h_after = compute_deps_hash(["six==1.17.0"], "3.13", "win_amd64", lockfile_path=str(lock))
    assert h_before != h_after

    cmd_uv = build_pip_install_cmd(
        ["six==1.17.0"],
        "/tmp/out",
        "3.13",
        "win_amd64",
        use_uv=True,
        lockfile_path=str(lock),
        index_url="https://pypi.office.internal/simple",
        find_links="/opt/wheels",
    )
    assert "--require-hashes" in cmd_uv
    assert "-r" in cmd_uv and str(lock) in cmd_uv
    assert "--index-url" in cmd_uv and "https://pypi.office.internal/simple" in cmd_uv
    assert "--find-links" in cmd_uv and "/opt/wheels" in cmd_uv
    assert "six==1.17.0" not in cmd_uv

    def fake_install(deps, target_dir, py_ver="3.13", plat="win_amd64", **kw):
        assert kw.get("lockfile_path") == str(lock)
        with open(f"{target_dir}/six.py", "w", encoding="utf-8") as fh:
            fh.write("__version__ = '1.17.0'\n")

    with patch("revit_wire.packaging.run_wheelhouse_install", side_effect=fake_install):
        dep_hash, zip_bytes, _, zip_sha = ensure_cached_wheelhouse_bundle(
            ["six==1.17.0"],
            server_py_ver="3.13",
            server_platform="win_amd64",
            cache_root=str(tmp_path / "cache"),
            lockfile_path=str(lock),
        )
        assert dep_hash == h_after
        assert len(zip_bytes) > 0
        assert len(zip_sha) == 64


def test_es256_bundle_signing_verification_pem_interop_and_manifest_invariance(tmp_path):
    import hashlib
    import shutil

    from revit_wire import (
        derive_public_key,
        format_public_key_pem,
        generate_signing_keypair,
        read_project_signature_file,
        sign_bundle_manifest,
        verify_bundle_manifest,
        write_project_signature_file,
    )

    priv_pem, pub_b64 = generate_signing_keypair()
    assert derive_public_key(priv_pem) == pub_b64
    pub_pem = format_public_key_pem(pub_b64)

    # Create project in checkout A and verify writing `.revit-rpc.sig` keeps manifest 100% invariant
    checkout_a = tmp_path / "ci_runner_checkout"
    (checkout_a / "tools").mkdir(parents=True)
    (checkout_a / "tools" / "doors.py").write_text("result = {'doors': 14}\n", encoding="utf-8")

    manifest_a = compute_project_manifest(str(checkout_a))
    mhash_a = compute_manifest_hash(manifest_a)
    deps_sha = hashlib.sha256(b"fake-wheelhouse-zip").hexdigest()

    sig = sign_bundle_manifest(manifest_a, priv_pem, deps_zip_sha256=deps_sha)
    write_project_signature_file(str(checkout_a), sig, mhash_a, deps_zip_sha256=deps_sha, public_key=pub_b64)

    # `.revit-rpc.sig` must NOT alter the project manifest hash!
    assert compute_project_manifest(str(checkout_a)) == manifest_a
    loaded_sig = read_project_signature_file(str(checkout_a))
    assert loaded_sig["signature"] == sig

    # Verify in a completely different checkout directory path using both raw SEC1 and SPKI PEM public keys
    checkout_b = tmp_path / "server_extracted_archive_dir"
    shutil.copytree(checkout_a, checkout_b)
    manifest_b = compute_project_manifest(str(checkout_b))
    assert verify_bundle_manifest(manifest_b, sig, [pub_b64], deps_zip_sha256=deps_sha) is True
    assert verify_bundle_manifest(manifest_b, sig, [pub_pem], deps_zip_sha256=deps_sha) is True

    # Tampering with either `.py` file hash or `deps_zip_sha256` or wrong key MUST fail verification
    _, other_pub = generate_signing_keypair()
    assert verify_bundle_manifest(manifest_b, sig, [other_pub], deps_zip_sha256=deps_sha) is False
    assert verify_bundle_manifest(manifest_b, sig, [pub_b64], deps_zip_sha256="0" * 64) is False
    tampered_manifest = dict(manifest_b)
    tampered_manifest["tools/doors.py"] = "f" * 64
    assert verify_bundle_manifest(tampered_manifest, sig, [pub_b64], deps_zip_sha256=deps_sha) is False

