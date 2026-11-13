import sys
from .client import exec_code, run

USAGE = (
    "Usage:\n"
    '  python -m revit_rpc [options] "<path/to/script_or_pkg | https://github.com/owner/repo>" [args...]\n'
    '  python -m revit_rpc [options] -m <module_name> [args...]\n'
    '  python -m revit_rpc [options] -c "<python_code>"\n\n'
    "Options:\n"
    "  -c, --code <code_str>      Execute inline Python code inside Revit\n"
    "  -m, --module               Treat target as an installed Python module (e.g. pytest)\n"
    "  --host <hostname>          Revit RPC server host (default: 127.0.0.1 or $REVIT_RPC_HOST)\n"
    "  --port <port>              Revit RPC server port (default: 9001 or $REVIT_RPC_PORT)\n"
    "  --url <http(s)://...>      Full Revit RPC server URL (or $REVIT_RPC_URL)\n"
    "  --token <bearer_token>     Optional Bearer token (or $REVIT_RPC_TOKEN)\n"
    "  --timeout <seconds>        Optional execution timeout in seconds (default: unlimited)\n"
    "  --file <name=path|path>    Stage an auxiliary file into the `files` builtin dict\n"
    "  --remote                   Force content-addressed remote file/dependency staging\n"
    "  --no-deps                  Skip installing pyproject.toml / requirements.txt dependencies\n"
    "  --force-deps, --no-cache   Force rebuilding/re-uploading cached dependencies and files\n"
    "  -h, --help                 Show this help message and exit"
)


def _parse_cli_args(argv):
    opts = {
        "install_deps": True,
        "force_deps": False,
        "is_module": False,
        "inline_code": None,
        "target": None,
        "module_args": [],
        "host": None,
        "port": None,
        "url": None,
        "token": None,
        "timeout": None,
        "extra_files": [],
        "remote": None,
    }

    i = 0
    while i < len(argv):
        arg = argv[i]
        if opts["target"] is None and opts["inline_code"] is None:
            if arg == "--no-deps":
                opts["install_deps"] = False
            elif arg in ("--force-deps", "--no-cache"):
                opts["force_deps"] = True
            elif arg == "--remote":
                opts["remote"] = True
            elif arg in ("-m", "--module"):
                opts["is_module"] = True
            elif arg in ("-c", "--code"):
                if i + 1 >= len(argv):
                    raise ValueError(f"{arg} requires a Python code string argument.")
                i += 1
                opts["inline_code"] = argv[i]
            elif arg == "--host":
                i += 1
                opts["host"] = argv[i]
            elif arg.startswith("--host="):
                opts["host"] = arg.split("=", 1)[1]
            elif arg == "--port":
                i += 1
                opts["port"] = int(argv[i])
            elif arg.startswith("--port="):
                opts["port"] = int(arg.split("=", 1)[1])
            elif arg == "--url":
                i += 1
                opts["url"] = argv[i]
            elif arg.startswith("--url="):
                opts["url"] = arg.split("=", 1)[1]
            elif arg == "--token":
                i += 1
                opts["token"] = argv[i]
            elif arg.startswith("--token="):
                opts["token"] = arg.split("=", 1)[1]
            elif arg == "--timeout":
                i += 1
                opts["timeout"] = float(argv[i])
            elif arg.startswith("--timeout="):
                opts["timeout"] = float(arg.split("=", 1)[1])
            elif arg in ("-f", "--file"):
                i += 1
                opts["extra_files"].append(argv[i])
            elif arg.startswith("--file="):
                opts["extra_files"].append(arg.split("=", 1)[1])
            elif arg in ("-h", "--help"):
                print(USAGE)
                sys.exit(0)
            else:
                opts["target"] = arg
        else:
            opts["module_args"].append(arg)
        i += 1

    return opts


def main(argv=None):
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    try:
        opts = _parse_cli_args(raw_argv)
    except Exception as e:
        print(f"Error parsing arguments: {e}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        sys.exit(2)

    if opts["inline_code"] is not None:
        code = opts["inline_code"]
        if code.strip():
            try:
                result = exec_code(
                    code,
                    host=opts["host"],
                    port=opts["port"],
                    url=opts["url"],
                    token=opts["token"],
                    timeout=opts["timeout"],
                )
                if result is not None:
                    print(result)
            except Exception as e:
                print(f"Error executing code: {e}", file=sys.stderr)
                sys.exit(1)
        return

    if opts["target"] is not None:
        try:
            result = run(
                opts["target"],
                cli_args=opts["module_args"] or None,
                host=opts["host"],
                port=opts["port"],
                url=opts["url"],
                token=opts["token"],
                timeout=opts["timeout"],
                install_deps=opts["install_deps"],
                force_deps=opts["force_deps"],
                is_module=opts["is_module"],
                extra_files=opts["extra_files"] or None,
                remote=opts["remote"],
            )
            if opts["is_module"]:
                if isinstance(result, int) and result != 0:
                    sys.exit(result)
            elif result is not None:
                print(result)
        except Exception as e:
            print(f"Error executing target: {e}", file=sys.stderr)
            sys.exit(1)
        return

    if not sys.stdin.isatty():
        code = sys.stdin.read()
        if code.strip():
            try:
                result = exec_code(
                    code,
                    host=opts["host"],
                    port=opts["port"],
                    url=opts["url"],
                    token=opts["token"],
                    timeout=opts["timeout"],
                )
                if result is not None:
                    print(result)
            except Exception as e:
                print(f"Error executing code: {e}", file=sys.stderr)
                sys.exit(1)
        return

    print(USAGE)
    sys.exit(1)


if __name__ == "__main__":
    main()

