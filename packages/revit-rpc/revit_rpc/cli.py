import json
import os
import sys

from . import __version__
from .client import (
    _DEFAULT_HOST,
    _DEFAULT_PORT,
    _normalize_client_host,
    configure,
    discover_instances,
    exec_code,
    get_config_path,
    load_config,
    reset_config,
    run,
    save_config,
)

USAGE = (
    "Usage:\n"
    '  python -m revit_rpc [options] "<path/to/script_or_pkg | https://github.com/owner/repo>" [args...]\n'
    "  python -m revit_rpc [options] -m <module_name> [args...]\n"
    '  python -m revit_rpc [options] -c "<python_code>"\n'
    "  python -m revit_rpc status [--host <hostname>]\n"
    "  python -m revit_rpc --configure [--local]\n"
    "  python -m revit_rpc config <set|get|show|reset> [key] [value] [--local]\n\n"
    "Options:\n"
    "  -c, --code <code_str>      Execute inline Python code inside Revit\n"
    "  -m, --module               Treat target as an installed Python module (e.g. pytest)\n"
    "  --host <hostname>          Revit RPC server host (default: 127.0.0.1, config, or $REVIT_RPC_HOST)\n"
    "  --port <port>              Revit RPC server port (default: 9001, config, or $REVIT_RPC_PORT)\n"
    "  --url <http(s)://...>      Full Revit RPC server URL (or config / $REVIT_RPC_URL)\n"
    "  --token <bearer_token>     Optional Bearer token (or config / $REVIT_RPC_TOKEN)\n"
    "  -t, --target <query>       Target a specific Revit instance by port, version, or document title\n"
    "  --save                     Persist --host / --port / --url / --token to config.json\n"
    "  --configure                Interactively configure and save host, port, and token\n"
    "  --status                   Discover and list active Revit RPC instances on the target host\n"
    "  --local                    Use project-local .revit-rpc/config.json when saving/resetting config\n"
    "  --timeout <seconds>        Optional execution timeout in seconds (default: unlimited)\n"
    "  --file <name=path|path>    Stage an auxiliary file into the `files` builtin dict\n"
    "  -d, --deps <pkg[,pkg...]>  Additional pip packages to stage for Revit's Python runtime\n"
    "  --remote                   Force content-addressed remote file/dependency staging\n"
    "  --no-deps                  Skip installing pyproject.toml / requirements.txt / .venv dependencies\n"
    "  --force-deps, --no-cache   Force rebuilding/re-uploading cached dependencies and files\n"
    "  -V, --version              Show revit-rpc version and exit\n"
    "  -h, --help                 Show this help message and exit"
)


def _parse_cli_args(argv):
    opts = {
        "install_deps": True,
        "force_deps": False,
        "is_module": False,
        "inline_code": None,
        "target": None,
        "target_instance": None,
        "module_args": [],
        "host": None,
        "port": None,
        "url": None,
        "token": None,
        "timeout": None,
        "extra_files": [],
        "dependencies": [],
        "remote": None,
        "save_config": False,
        "configure": False,
        "status": False,
        "project_local": False,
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
            elif arg == "--save":
                opts["save_config"] = True
            elif arg == "--configure":
                opts["configure"] = True
            elif arg in ("--status", "status") and (arg == "--status" or (not opts["is_module"] and not os.path.exists("status"))):
                opts["status"] = True
            elif arg == "--local":
                opts["project_local"] = True
            elif arg in ("-m", "--module"):
                opts["is_module"] = True
            elif arg in ("-c", "--code"):
                if i + 1 >= len(argv):
                    raise ValueError(f"{arg} requires a Python code string argument.")
                i += 1
                opts["inline_code"] = argv[i]
            elif arg in ("-t", "--target"):
                if i + 1 >= len(argv):
                    raise ValueError(f"{arg} requires a port, version, or document name query.")
                i += 1
                opts["target_instance"] = argv[i]
            elif arg.startswith("--target="):
                opts["target_instance"] = arg.split("=", 1)[1]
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
            elif arg in ("-d", "--deps", "--dependencies"):
                if i + 1 >= len(argv):
                    raise ValueError(f"{arg} requires a package specification argument.")
                i += 1
                opts["dependencies"].append(argv[i])
            elif arg.startswith(("--deps=", "--dependencies=")):
                opts["dependencies"].append(arg.split("=", 1)[1])
            elif arg in ("-V", "--version"):
                print(f"revit-rpc {__version__}")
                sys.exit(0)
            elif arg in ("-h", "--help"):
                print(USAGE)
                sys.exit(0)
            else:
                opts["target"] = arg
        else:
            opts["module_args"].append(arg)
        i += 1

    return opts


def _handle_config_subcommand(sub_args, project_local=False):
    filtered = []
    for a in sub_args:
        if a == "--local":
            project_local = True
        else:
            filtered.append(a)

    action = filtered[0].lower() if filtered else "show"
    if action in ("show", "get"):
        cfg = load_config(include_project_local=True)
        if len(filtered) >= 2:
            key = filtered[1].lower()
            val = cfg.get(key)
            if val is not None:
                print(val)
            return
        path = get_config_path(project_local=project_local)
        effective_host = os.environ.get("REVIT_RPC_HOST") or cfg.get("host") or _DEFAULT_HOST
        effective_port = int(os.environ.get("REVIT_RPC_PORT") or cfg.get("port") or _DEFAULT_PORT)
        out = {
            "config_path": path,
            "saved": cfg,
            "effective": {
                "host": effective_host,
                "port": effective_port,
                "url": os.environ.get("REVIT_RPC_URL") or cfg.get("url"),
                "token_set": bool(os.environ.get("REVIT_RPC_TOKEN") or cfg.get("token")),
            },
        }
        print(json.dumps(out, indent=2))
        return

    if action == "set":
        if len(filtered) < 3:
            print("Usage: python -m revit_rpc config set <host|port|url|token> <value> [--local]", file=sys.stderr)
            sys.exit(2)
        key = filtered[1].lower()
        val = filtered[2]
        if key not in ("host", "port", "url", "token"):
            print(f"Unknown config key '{key}'. Expected one of: host, port, url, token.", file=sys.stderr)
            sys.exit(2)
        saved, path = save_config({key: val}, project_local=project_local)
        print(f"Saved {key}={saved.get(key)} to {path}")
        return

    if action in ("reset", "clear"):
        path = reset_config(project_local=project_local)
        print(f"Reset Revit RPC configuration ({path})")
        return

    print(f"Unknown config action '{action}'. Expected: set, get, show, or reset.", file=sys.stderr)
    sys.exit(2)


def _handle_status(opts):
    cfg = load_config()
    target_host = _normalize_client_host(
        opts["host"] or os.environ.get("REVIT_RPC_HOST") or cfg.get("host") or _DEFAULT_HOST
    )
    start_port = int(
        opts["port"] or os.environ.get("REVIT_RPC_PORT") or cfg.get("port") or _DEFAULT_PORT
    )
    count = 1 if opts["port"] is not None else 5
    instances = discover_instances(
        host=target_host,
        start_port=start_port,
        count=count,
        token=opts["token"],
    )
    if not instances:
        port_desc = f"port {start_port}" if count == 1 else f"ports {start_port}-{start_port + count - 1}"
        print(f"No active Revit RPC instances found on {target_host} (probed {port_desc}).")
        sys.exit(1)

    print(f"Active Revit RPC instance(s) on {target_host}:")
    for inst in instances:
        port = inst.get("port")
        pid = inst.get("pid", "?")
        ver = inst.get("version") or "Revit (headless/mock)"
        doc = inst.get("document") or "(no active document)"
        py_ver = inst.get("python_version", "?")
        print(f"  - {target_host}:{port} | version: {ver} | document: {doc} | pid: {pid} | python: {py_ver}")


def main(argv=None):
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    try:
        opts = _parse_cli_args(raw_argv)
    except Exception as e:
        print(f"Error parsing arguments: {e}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        sys.exit(2)

    if opts["save_config"]:
        updates = {}
        for k in ("host", "port", "url", "token"):
            if opts[k] is not None:
                updates[k] = opts[k]
        if updates:
            saved, path = save_config(updates, project_local=opts["project_local"])
            print(f"Saved configuration to {path}", file=sys.stderr)

    if opts["configure"]:
        has_explicit = any(opts[k] is not None for k in ("host", "port", "url", "token"))
        saved, path = configure(
            host=opts["host"],
            port=opts["port"],
            url=opts["url"],
            token=opts["token"],
            project_local=opts["project_local"],
            interactive=not has_explicit,
        )
        print(f"Configuration saved to {path}: {json.dumps(saved)}")
        return

    if opts["target"] == "config" and not opts["is_module"]:
        _handle_config_subcommand(opts["module_args"], project_local=opts["project_local"])
        return

    if opts["status"] or (opts["target"] == "status" and not opts["is_module"] and not os.path.exists("status")):
        _handle_status(opts)
        return

    extra_target_kw = (
        {"target_instance": opts["target_instance"]}
        if opts["target_instance"] is not None
        else {}
    )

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
                    **extra_target_kw,
                )
                if result is not None:
                    print(result)
            except Exception as e:
                print(f"Error executing code: {e}", file=sys.stderr)
                sys.exit(1)
        return

    if opts["target"] is not None:
        extra_run_kw = dict(extra_target_kw)
        if opts["dependencies"]:
            extra_run_kw["dependencies"] = opts["dependencies"]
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
                **extra_run_kw,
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
                    **extra_target_kw,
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
