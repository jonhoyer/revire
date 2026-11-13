"""
Unit tests for `revit_rpc.deps`: target & entry-point resolution, `-m` CLI module
resolution, client runtime `site-packages` discovery, `pyproject.toml` dependency
parsing, ABI-aware pip command generation, and lockfile caching.
"""
import os
import sys
import sysconfig
from unittest.mock import MagicMock, patch

import pytest

from revit_rpc import deps


def test_resolve_target_raises_clean_file_not_found_on_typo(tmp_path):
    """Mistyped paths raise FileNotFoundError instead of being guessed as inline Python code."""
    with pytest.raises(FileNotFoundError, match="Target path not found"):
        deps.resolve_target(str(tmp_path / "non_existent_script.py"))


def test_resolve_target_named_module_with_test_file_arg(tmp_path):
    project_root = tmp_path / "my_project"
    tests_dir = project_root / "tests"
    src_dir = project_root / "src"
    tests_dir.mkdir(parents=True)
    src_dir.mkdir(parents=True)

    (project_root / "pyproject.toml").write_text(
        '[project]\nname = "my-pkg"\ndependencies = ["shapely"]\n',
        encoding="utf-8",
    )
    test_file = tests_dir / "sample_test.py"
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    resolved = deps.resolve_target("pytest", cli_args=[f"{test_file}::test_ok", "-v"], is_module=True)
    assert resolved.module_name == "pytest"
    assert resolved.entry_file is None
    assert resolved.project_root == str(project_root)
    assert str(src_dir) in resolved.sys_paths
    assert str(project_root) in resolved.sys_paths
    assert resolved.dependencies == ["shapely"]


def test_get_client_site_packages_discovers_active_runtime_dirs():
    site_dirs = deps.get_client_site_packages()
    assert isinstance(site_dirs, list)
    assert len(site_dirs) >= 1
    assert all(os.path.isdir(d) for d in site_dirs)


def test_parse_pyproject_extracts_deps_and_filters_revit_rpc(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        'name = "wall-tools"\n'
        'version = "0.1.0"\n'
        "dependencies = [\n"
        '    "shapely>=2.0",\n'
        '    "revit-rpc>=0.1.0",\n'
        '    "revit_rpc",\n'
        '    "pydantic == 2.5.*", # inline comment\n'
        "]\n",
        encoding="utf-8",
    )

    name, parsed_deps = deps.parse_pyproject(str(pyproject))
    assert name == "wall-tools"
    assert parsed_deps == ["shapely>=2.0", "pydantic == 2.5.*"]


def test_resolve_target_package_and_project_root(tmp_path):
    project_root = tmp_path / "my_project"
    pkg_dir = project_root / "my_pkg"
    pkg_dir.mkdir(parents=True)

    (project_root / "pyproject.toml").write_text(
        '[project]\nname = "my-pkg"\ndependencies = ["shapely"]\n',
        encoding="utf-8",
    )
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    main_py = pkg_dir / "__main__.py"
    main_py.write_text("result = 42\n", encoding="utf-8")

    res_root = deps.resolve_target(str(project_root))
    assert res_root.entry_file == str(main_py)
    assert res_root.project_root == str(project_root)
    assert str(project_root) in res_root.sys_paths

    res_pkg = deps.resolve_target(str(pkg_dir))
    assert res_pkg.entry_file == str(main_py)
    assert res_pkg.project_root == str(project_root)


def test_build_pip_install_cmd_matching_vs_cross_version():
    local_ver = f"{sys.version_info[0]}.{sys.version_info[1]}"
    local_plat = sysconfig.get_platform().replace("-", "_").replace(".", "_")

    cmd_same = deps.build_pip_install_cmd(
        ["shapely>=2.0"], "/tmp/site-packages", local_ver, local_plat, use_uv=False
    )
    assert "--python-version" not in cmd_same
    assert "--only-binary=:all:" not in cmd_same
    assert cmd_same[-1] == "shapely>=2.0"

    cmd_cross = deps.build_pip_install_cmd(
        ["shapely>=2.0"], "/tmp/site-packages", "3.9", "win_amd64", use_uv=False
    )
    assert "--python-version" in cmd_cross
    assert "3.9" in cmd_cross
    assert "--platform" in cmd_cross
    assert "win_amd64" in cmd_cross
    assert "--only-binary=:all:" in cmd_cross


def test_ensure_dependencies_caches_with_lock_file(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["six>=1.16"]\n',
        encoding="utf-8",
    )

    mock_proc = MagicMock(returncode=0, stdout="", stderr="")
    with patch("revit_rpc.deps.get_server_runtime_info", return_value=("3.11", "win_amd64")), patch(
        "revit_wire.packaging.subprocess.run", return_value=mock_proc
    ) as mock_run:
        site_pkgs_1 = deps.ensure_dependencies(str(tmp_path))
        assert site_pkgs_1 == str(tmp_path / ".revit-rpc" / "site-packages")
        assert mock_run.call_count == 1
        assert (tmp_path / ".revit-rpc" / "lock.json").is_file()

        site_pkgs_2 = deps.ensure_dependencies(str(tmp_path))
        assert site_pkgs_2 == site_pkgs_1
        assert mock_run.call_count == 1

        deps.ensure_dependencies(str(tmp_path), force=True)
        assert mock_run.call_count == 2

