from io import StringIO
from unittest.mock import patch

import pytest

from revit_rpc import cli as revit


def test_revit_cli_inline_code_flag():
    """Verify `revit-rpc -c "<code>"` runs inline Python code via exec_code (and forwards `--remote`)."""
    with patch("sys.argv", ["revit", "-c", "print('hello from cli')"]), patch(
        "sys.stdin.isatty", return_value=True
    ), patch("revit_rpc.cli.exec_code", return_value="hello from cli") as mock_exec_code, patch(
        "sys.stdout", new_callable=StringIO
    ) as mock_stdout:
        revit.main()
        mock_exec_code.assert_called_once_with(
            "print('hello from cli')",
            host=None,
            port=None,
            url=None,
            token=None,
            timeout=None,
        )
        assert mock_stdout.getvalue() == "hello from cli\n"

    with patch("sys.argv", ["revit", "--remote", "-c", "1 + 1"]), patch(
        "sys.stdin.isatty", return_value=True
    ), patch("revit_rpc.cli.exec_code", return_value=2) as mock_remote_exec, patch(
        "sys.stdout", new_callable=StringIO
    ):
        revit.main()
        mock_remote_exec.assert_called_once_with(
            "1 + 1",
            host=None,
            port=None,
            url=None,
            token=None,
            timeout=None,
            remote=True,
        )


def test_revit_cli_stdin():
    """Verify `revit-rpc` runs code passed via stdin."""
    with patch("sys.argv", ["revit"]), patch("sys.stdin.isatty", return_value=False), patch(
        "sys.stdin.read", return_value="print('hello from stdin')"
    ), patch("revit_rpc.cli.exec_code", return_value="hello from stdin") as mock_exec_code, patch(
        "sys.stdout", new_callable=StringIO
    ) as mock_stdout:
        revit.main()
        mock_exec_code.assert_called_once_with(
            "print('hello from stdin')",
            host=None,
            port=None,
            url=None,
            token=None,
            timeout=None,
        )
        assert mock_stdout.getvalue() == "hello from stdin\n"


def test_revit_cli_no_args():
    """Verify `revit-rpc` prints usage and exits when no args or stdin are provided."""
    with patch("sys.argv", ["revit"]), patch("sys.stdin.isatty", return_value=True), patch(
        "sys.stdout", new_callable=StringIO
    ) as mock_stdout, pytest.raises(SystemExit) as excinfo:
        revit.main()
    assert excinfo.value.code == 1
    assert "Usage:" in mock_stdout.getvalue()


def test_revit_cli_module_directory_and_github_url(tmp_path):
    """Verify `revit-rpc <target> [args...]` calls `run` with CLI arguments and flags."""
    pkg_dir = tmp_path / "my_module"
    pkg_dir.mkdir()
    (pkg_dir / "__main__.py").write_text("result = 'ok'\n", encoding="utf-8")

    with patch(
        "sys.argv",
        ["revit", "--no-deps", "--force-deps", "--host", "10.0.0.5", "--port", "9005", str(pkg_dir), "--floor", "L1"],
    ), patch("sys.stdin.isatty", return_value=True), patch(
        "revit_rpc.cli.run", return_value="module_output"
    ) as mock_run, patch("sys.stdout", new_callable=StringIO) as mock_stdout:
        revit.main()
        mock_run.assert_called_once_with(
            str(pkg_dir),
            cli_args=["--floor", "L1"],
            host="10.0.0.5",
            port=9005,
            url=None,
            token=None,
            timeout=None,
            install_deps=False,
            force_deps=True,
            is_module=False,
            extra_files=None,
            remote=None,
        )
        assert mock_stdout.getvalue() == "module_output\n"


def test_revit_cli_named_module_pytest_forwards_args_and_exit_code():
    """Verify `python -m revit_rpc -m pytest <file> -v` runs `pytest` and propagates exit code."""
    with patch("sys.argv", ["revit", "-m", "pytest", "tests/some_test.py", "-v"]), patch(
        "sys.stdin.isatty", return_value=True
    ), patch("revit_rpc.cli.run", return_value=0) as mock_run, patch(
        "sys.stdout", new_callable=StringIO
    ) as mock_stdout:
        revit.main()
        mock_run.assert_called_once_with(
            "pytest",
            cli_args=["tests/some_test.py", "-v"],
            host=None,
            port=None,
            url=None,
            token=None,
            timeout=None,
            install_deps=True,
            force_deps=False,
            is_module=True,
            extra_files=None,
            remote=None,
        )
        assert mock_stdout.getvalue() == ""

    with patch("sys.argv", ["revit", "-m", "pytest", "tests/some_test.py"]), patch(
        "sys.stdin.isatty", return_value=True
    ), patch("revit_rpc.cli.run", return_value=1), pytest.raises(SystemExit) as excinfo:
        revit.main()
    assert excinfo.value.code == 1


def test_revit_cli_deps_flag_bare_shorthand_and_complex_pep508(tmp_path):
    """Verify `-d / --deps` expands bare comma shorthand while preserving PEP 508 specs with commas."""
    script = tmp_path / "run_me.py"
    script.write_text("result = 1\n", encoding="utf-8")

    marker_spec = 'requests>=2.28; python_version >= "3.10" and sys_platform == "win32"'
    url_spec = "pkg @ https://example.com/wheels/pkg-1.0,build2-py3-none-any.whl"

    with patch(
        "sys.argv",
        [
            "revit",
            "-d",
            "openpyxl,pillow",
            "--deps=pypdfium2",
            "-d",
            "numpy>=1.20,<2.0",
            "-d",
            "pydantic[email,dotenv]>=2.0",
            "-d",
            marker_spec,
            "-d",
            url_spec,
            str(script),
        ],
    ), patch("sys.stdin.isatty", return_value=True), patch(
        "revit_rpc.cli.run", return_value=1
    ) as mock_run, patch("sys.stdout", new_callable=StringIO):
        revit.main()
        assert mock_run.call_args.kwargs["dependencies"] == [
            "openpyxl",
            "pillow",
            "pypdfium2",
            "numpy>=1.20,<2.0",
            "pydantic[email,dotenv]>=2.0",
            marker_spec,
            url_spec,
        ]


def test_revit_cli_version_flag():
    from revit_rpc import __version__

    with patch("sys.stdout", new_callable=StringIO) as mock_stdout, pytest.raises(SystemExit) as excinfo:
        revit.main(["--version"])
    assert excinfo.value.code == 0
    assert mock_stdout.getvalue().strip() == f"revit-rpc {__version__}"
