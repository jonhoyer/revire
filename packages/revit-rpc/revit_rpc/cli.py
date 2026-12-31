import json
import os
import sys

from revit_wire.packaging import (
    compute_manifest_hash,
    compute_project_manifest,
    discover_project_dependencies,
    discover_project_lockfile,
    ensure_cached_wheelhouse_bundle,
    split_bare_comma_shorthand,
)
from revit_wire.signing import (
    derive_public_key,
    format_public_key_pem,
    generate_signing_keypair,
    sign_bundle_manifest,
    write_project_signature_file,
)

from . import __version__
from .client import (
    DEFAULT_DISCOVERY_COUNT,
    _DEFAULT_HOST,
    _DEFAULT_PORT,
    _normalize_client_host,
    configure,
    discover_instances,
    exec_code,
    get_config_path,
    get_config_value,
    load_config,
    reset_config,
    run,
    save_config,
)
from .safeguard import normalize_execution_mode
from .utils import setup_excepthook

USAGE = (
    "Usage:\n"
    '  python -m revit_rpc [options] "<path/to/script_or_pkg | https://github.com/owner/repo>" [args...]\n'
    "  python -m revit_rpc [options] -m <module_name> [args...]\n"
    '  python -m revit_rpc [options] -c "<python_code>"\n'
    "  python -m revit_rpc status [--host <hostname>]\n"
    "  python -m revit_rpc --configure [--local]\n"
    "  python -m revit_rpc config <set|get|show|reset> [key] [value] [--local]\n"
    "  python -m revit_rpc keygen [--out-private <pem_path>] [--out-public <pub_path>]\n"
    "  python -m revit_rpc sign <project_dir> --key <private_key_pem_or_path> [--python-version 3.13] [--platform win_amd64]\n\n"
    "Options:\n"
    "  -c, --code <code_str>      Execute inline Python code inside Revit\n"
    "  -m, --module               Treat target as an installed Python module (e.g. pytest)\n"
    "  --mode <read|write|dry-run> Per-call transaction mode (read/dry-run force rollback; write commits if permitted)\n"
    "  --label <text>             Human-readable label shown in Revit's Undo stack for write calls\n"
    "  --start-timeout <seconds>  Fail fast with RevitUIBusyError if Revit's UI thread is blocked (e.g. modal dialog)\n"
    "  --host <hostname>          Client target Revit RPC host (default: 127.0.0.1, config, or $REVIT_RPC_HOST)\n"
    "  --bind-host <hostname>     Server bind interface when saving config ($REVIT_RPC_BIND_HOST)\n"
    "  --port <port>              Revit RPC server port (default: 9001, config, or $REVIT_RPC_PORT)\n"
    "  --url <http(s)://...>      Full Revit RPC server URL (or config / $REVIT_RPC_URL)\n"
    "  --token <bearer_token>     Optional Bearer token (or config / $REVIT_RPC_TOKEN)\n"
    "  -t, --target <query>       Target a specific Revit instance by port, version, or document title\n"
    "  --save                     Persist --host / --bind-host / --port / --url / --token to config.json\n"
    "  --configure                Interactively configure and save host, port, and token\n"
    "  --status                   Discover and list active Revit RPC instances on the target host\n"
    "  --local                    Use project-local .revit-rpc/config.json when saving/resetting config\n"
    "  --timeout <seconds>        Optional execution timeout in seconds (default: unlimited)\n"
    "  --file <name=path|path>    Stage an auxiliary file into the `files` builtin dict\n"
    "  -d, --deps <pkg[,pkg...]>  Additional pip packages to stage (bare comma shorthand or repeat -d for full specs)\n"
    "  --remote                   Force content-addressed remote file/dependency staging\n"
    "  --no-deps                  Skip installing pyproject.toml / requirements.txt / .venv dependencies\n"
    "  --force-deps, --no-cache   Force rebuilding/re-uploading cached dependencies and files\n"
    "  -V, --version              Show revit-rpc version and exit\n"
    "  -h, --help                 Show this help message and exit"
)

_SAVEABLE_CLI_OPTS = ("host", "bind_host", "port", "url", "token")
_ALLOWED_CONFIG_KEYS = (
    "host",
    "bind_host",
    "port",
    "url",
    "token",
    "user",
    "hub.enabled",
    "hub.url",
    "hub.token",
    "hub.token_command",
    "hub.reconnect_max_seconds",
    "hub.ping_interval_seconds",
    "server.enabled",
    "server.bind_host",
    "server.port",
    "server.token",
    "security.allow_adhoc_exec",
    "security.write_policy",
    "security.package_policy",
)


def _is_secret_config_key(key):
    leaf = str(key or "").split(".")[-1].lower()
    return leaf == "token"


def _redact_config(cfg):
    redacted = {}
    for k, v in (cfg or {}).items():
        if isinstance(v, dict):
            redacted[k] = _redact_config(v)
        elif _is_secret_config_key(k) and v:
            redacted[k] = "***"
        else:
            redacted[k] = v
    return redacted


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
        "bind_host": None,
        "port": None,
        "url": None,
        "token": None,
        "timeout": None,
        "start_timeout": None,
        "mode": None,
        "label": None,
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
            elif arg == "--mode":
                if i + 1 >= len(argv):
                    raise ValueError("--mode requires one of: read, write, dry-run.")
                i += 1
                opts["mode"] = normalize_execution_mode(argv[i])
            elif arg.startswith("--mode="):
                opts["mode"] = normalize_execution_mode(arg.split("=", 1)[1])
            elif arg == "--label":
                if i + 1 >= len(argv):
                    raise ValueError("--label requires a text argument.")
                i += 1
                opts["label"] = argv[i]
            elif arg.startswith("--label="):
                opts["label"] = arg.split("=", 1)[1]
            elif arg == "--start-timeout":
                if i + 1 >= len(argv):
                    raise ValueError("--start-timeout requires a seconds argument.")
                i += 1
                opts["start_timeout"] = float(argv[i])
            elif arg.startswith("--start-timeout="):
                opts["start_timeout"] = float(arg.split("=", 1)[1])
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
            elif arg == "--bind-host":
                i += 1
                opts["bind_host"] = argv[i]
            elif arg.startswith("--bind-host="):
                opts["bind_host"] = arg.split("=", 1)[1]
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
                opts["dependencies"].extend(split_bare_comma_shorthand(argv[i]))
            elif arg.startswith(("--deps=", "--dependencies=")):
                opts["dependencies"].extend(split_bare_comma_shorthand(arg.split("=", 1)[1]))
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
            key = filtered[1].lower().replace("-", "_")
            if _is_secret_config_key(key):
                env_tok = os.environ.get("REVIT_RPC_HUB_TOKEN") if key == "hub.token" else os.environ.get("REVIT_RPC_TOKEN")
                tok_set = bool(env_tok or get_config_value(cfg, key))
                print("***" if tok_set else "")
                return
            val = get_config_value(cfg, key)
            if val is not None:
                print(json.dumps(val) if isinstance(val, (dict, list)) else val)
            return
        path = get_config_path(project_local=project_local)
        effective_host = os.environ.get("REVIT_RPC_HOST") or cfg.get("host") or _DEFAULT_HOST
        effective_bind_host = (
            os.environ.get("REVIT_RPC_BIND_HOST")
            or get_config_value(cfg, "server.bind_host")
            or cfg.get("bind_host")
            or _DEFAULT_HOST
        )
        effective_port = int(
            os.environ.get("REVIT_RPC_PORT")
            or get_config_value(cfg, "server.port")
            or cfg.get("port")
            or _DEFAULT_PORT
        )
        token_set = bool(
            os.environ.get("REVIT_RPC_TOKEN")
            or get_config_value(cfg, "server.token")
            or cfg.get("token")
        )
        hub_token_set = bool(
            os.environ.get("REVIT_RPC_HUB_TOKEN") or get_config_value(cfg, "hub.token")
        )
        out = {
            "config_path": path,
            "saved": _redact_config(cfg),
            "token_set": token_set,
            "effective": {
                "host": effective_host,
                "bind_host": effective_bind_host,
                "port": effective_port,
                "url": os.environ.get("REVIT_RPC_URL") or cfg.get("url"),
                "token_set": token_set,
                "hub_url": os.environ.get("REVIT_RPC_HUB_URL") or get_config_value(cfg, "hub.url"),
                "hub_token_set": hub_token_set,
            },
        }
        print(json.dumps(out, indent=2))
        return

    if action == "set":
        if len(filtered) < 2:
            print(
                f"Usage: python -m revit_rpc config set <key> <value> [--local]\nAllowed keys: {', '.join(_ALLOWED_CONFIG_KEYS)}",
                file=sys.stderr,
            )
            sys.exit(2)
        key = filtered[1].lower().replace("-", "_")
        val = filtered[2] if len(filtered) >= 3 else ""
        if key not in _ALLOWED_CONFIG_KEYS:
            print(
                f"Unknown config key '{key}'. Expected one of: {', '.join(_ALLOWED_CONFIG_KEYS)}.",
                file=sys.stderr,
            )
            sys.exit(2)
        if len(filtered) < 3 and not _is_secret_config_key(key):
            print(
                "Usage: python -m revit_rpc config set <key> <value> [--local]",
                file=sys.stderr,
            )
            sys.exit(2)
        saved, path = save_config({key: val}, project_local=project_local)
        if _is_secret_config_key(key):
            tok_set = bool(get_config_value(saved, key))
            disp = "***" if tok_set else "(unset)"
            print(f"Saved {key}={disp} (token_set={tok_set}) to {path}")
        else:
            print(f"Saved {key}={get_config_value(saved, key)} to {path}")
        return

    if action in ("reset", "clear"):
        path = reset_config(project_local=project_local)
        print(f"Reset Revit RPC configuration ({path})")
        return

    print(f"Unknown config action '{action}'. Expected: set, get, show, or reset.", file=sys.stderr)
    sys.exit(2)


def _handle_keygen_subcommand(sub_args):
    out_priv = None
    out_pub = None
    pem_pub = False
    i = 0
    while i < len(sub_args):
        a = sub_args[i]
        if a == "--out-private" and i + 1 < len(sub_args):
            i += 1
            out_priv = sub_args[i]
        elif a.startswith("--out-private="):
            out_priv = a.split("=", 1)[1]
        elif a == "--out-public" and i + 1 < len(sub_args):
            i += 1
            out_pub = sub_args[i]
        elif a.startswith("--out-public="):
            out_pub = a.split("=", 1)[1]
        elif a == "--pem-public":
            pem_pub = True
        elif a in ("-h", "--help"):
            print("Usage: python -m revit_rpc keygen [--out-private <pem_path>] [--out-public <pub_path>] [--pem-public]")
            return
        else:
            raise ValueError(f"Unknown keygen option: {a}")
        i += 1

    priv_pem, pub_b64url = generate_signing_keypair()
    pub_pem = format_public_key_pem(pub_b64url)

    if out_priv:
        abs_priv = os.path.abspath(out_priv)
        os.makedirs(os.path.dirname(abs_priv) or ".", exist_ok=True)
        with open(abs_priv, "w", encoding="utf-8") as fh:
            fh.write(priv_pem)
        try:
            os.chmod(abs_priv, 0o600)
        except OSError:
            pass

    if out_pub:
        abs_pub = os.path.abspath(out_pub)
        os.makedirs(os.path.dirname(abs_pub) or ".", exist_ok=True)
        pub_content = pub_pem if (pem_pub or abs_pub.lower().endswith(".pem")) else (pub_b64url + "\n")
        with open(abs_pub, "w", encoding="utf-8") as fh:
            fh.write(pub_content)

    if out_priv or out_pub:
        print(
            json.dumps(
                {
                    "private_key_path": os.path.abspath(out_priv) if out_priv else None,
                    "public_key_path": os.path.abspath(out_pub) if out_pub else None,
                    "public_key": pub_b64url,
                },
                indent=2,
            )
        )
    else:
        print(
            json.dumps(
                {
                    "private_key_pem": priv_pem,
                    "public_key": pub_b64url,
                    "public_key_pem": pub_pem,
                },
                indent=2,
            )
        )


def _handle_sign_subcommand(sub_args):
    project_dir = None
    key_arg = None
    py_ver = "3.13"
    platform_tag = "win_amd64"
    include_deps = True

    i = 0
    while i < len(sub_args):
        a = sub_args[i]
        if a in ("-k", "--key") and i + 1 < len(sub_args):
            i += 1
            key_arg = sub_args[i]
        elif a.startswith("--key="):
            key_arg = a.split("=", 1)[1]
        elif a == "--python-version" and i + 1 < len(sub_args):
            i += 1
            py_ver = sub_args[i]
        elif a.startswith("--python-version="):
            py_ver = a.split("=", 1)[1]
        elif a == "--platform" and i + 1 < len(sub_args):
            i += 1
            platform_tag = sub_args[i]
        elif a.startswith("--platform="):
            platform_tag = a.split("=", 1)[1]
        elif a == "--no-deps":
            include_deps = False
        elif a in ("-h", "--help"):
            print(
                "Usage: python -m revit_rpc sign <project_dir> --key <private_key_pem_or_path> "
                "[--python-version 3.13] [--platform win_amd64] [--no-deps]"
            )
            return
        elif project_dir is None and not a.startswith("-"):
            project_dir = a
        else:
            raise ValueError(f"Unknown sign argument: {a}")
        i += 1

    if not project_dir:
        raise ValueError("sign requires a <project_dir> argument.")
    abs_root = os.path.abspath(project_dir)
    if not os.path.isdir(abs_root):
        raise FileNotFoundError(f"Project directory not found: '{abs_root}'")

    raw_key_source = key_arg or os.environ.get("REVIT_RPC_SIGNING_KEY")
    if not raw_key_source:
        raise ValueError("sign requires --key <private_key_pem_or_path> (or $REVIT_RPC_SIGNING_KEY).")
    if os.path.isfile(raw_key_source):
        with open(raw_key_source, "r", encoding="utf-8") as fh:
            priv_key = fh.read()
    else:
        priv_key = raw_key_source

    manifest = compute_project_manifest(abs_root)
    manifest_hash = compute_manifest_hash(manifest)
    deps_zip_sha256 = None

    if include_deps:
        deps = discover_project_dependencies(abs_root)
        lockfile = discover_project_lockfile(abs_root)
        if deps or lockfile:
            _, _, _, deps_zip_sha256 = ensure_cached_wheelhouse_bundle(
                deps,
                server_py_ver=py_ver,
                server_platform=platform_tag,
                lockfile_path=lockfile,
            )

    sig = sign_bundle_manifest(manifest, priv_key, deps_zip_sha256=deps_zip_sha256)
    pub_key = derive_public_key(priv_key)
    sig_path = write_project_signature_file(
        abs_root,
        sig,
        manifest_hash,
        deps_zip_sha256=deps_zip_sha256,
        public_key=pub_key,
    )
    print(
        json.dumps(
            {
                "signature_file": sig_path,
                "files_signed": len(manifest),
                "manifest_hash": manifest_hash,
                "deps_zip_sha256": deps_zip_sha256,
                "public_key": pub_key,
                "signature": sig,
            },
            indent=2,
        )
    )


def _handle_status(opts):
    cfg = load_config()
    target_host = _normalize_client_host(
        opts["host"] or os.environ.get("REVIT_RPC_HOST") or cfg.get("host") or _DEFAULT_HOST
    )
    start_port = int(
        opts["port"]
        or os.environ.get("REVIT_RPC_PORT")
        or get_config_value(cfg, "server.port")
        or cfg.get("port")
        or _DEFAULT_PORT
    )
    count = 1 if opts["port"] is not None else DEFAULT_DISCOVERY_COUNT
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
    if argv is None:
        setup_excepthook()
        raw_argv = sys.argv[1:]
    else:
        raw_argv = list(argv)

    if raw_argv and raw_argv[0] in ("keygen", "sign") and not os.path.exists(raw_argv[0]):
        try:
            if raw_argv[0] == "keygen":
                _handle_keygen_subcommand(raw_argv[1:])
            else:
                _handle_sign_subcommand(raw_argv[1:])
            return
        except Exception as e:
            print(f"Error running {raw_argv[0]}: {e}", file=sys.stderr)
            sys.exit(2)

    try:
        opts = _parse_cli_args(raw_argv)
    except Exception as e:
        print(f"Error parsing arguments: {e}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        sys.exit(2)

    if opts["save_config"]:
        updates = {}
        for k in _SAVEABLE_CLI_OPTS:
            if opts[k] is not None:
                updates[k] = opts[k]
        if updates:
            saved, path = save_config(updates, project_local=opts["project_local"])
            print(f"Saved configuration to {path}", file=sys.stderr)

    if opts["configure"]:
        has_explicit = any(opts[k] is not None for k in _SAVEABLE_CLI_OPTS)
        saved, path = configure(
            host=opts["host"],
            bind_host=opts["bind_host"],
            port=opts["port"],
            url=opts["url"],
            token=opts["token"],
            project_local=opts["project_local"],
            interactive=not has_explicit,
        )
        summary = _redact_config(saved)
        summary["token_set"] = bool(saved.get("token"))
        print(f"Configuration saved to {path}: {json.dumps(summary)}")
        return

    if opts["target"] == "config" and not opts["is_module"]:
        _handle_config_subcommand(opts["module_args"], project_local=opts["project_local"])
        return

    if opts["status"] or (opts["target"] == "status" and not opts["is_module"] and not os.path.exists("status")):
        _handle_status(opts)
        return

    extra_target_kw = dict()
    if opts["target_instance"] is not None:
        extra_target_kw["target_instance"] = opts["target_instance"]
    if opts["remote"] is not None:
        extra_target_kw["remote"] = opts["remote"]
    if opts["mode"] is not None:
        extra_target_kw["mode"] = opts["mode"]
    if opts["label"] is not None:
        extra_target_kw["label"] = opts["label"]
    if opts["start_timeout"] is not None:
        extra_target_kw["start_timeout"] = opts["start_timeout"]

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
        extra_run_kw = {}
        if opts["target_instance"] is not None:
            extra_run_kw["target_instance"] = opts["target_instance"]
        if opts["dependencies"]:
            extra_run_kw["dependencies"] = opts["dependencies"]
        if opts["mode"] is not None:
            extra_run_kw["mode"] = opts["mode"]
        if opts["label"] is not None:
            extra_run_kw["label"] = opts["label"]
        if opts["start_timeout"] is not None:
            extra_run_kw["start_timeout"] = opts["start_timeout"]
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
