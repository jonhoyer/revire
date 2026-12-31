"""
Stateless per-call module loading for `revit-rpc`.

Every call to `run_as_main` or `run_named_module` purges all user-authored
modules imported since server startup before loading from disk, so edits
always take effect immediately with no stale module state surviving between
separate RPC calls.

Installed packages (anything living under Python's stdlib or a `site-packages`
directory, including `.revit-rpc/site-packages` and remote cached wheelhouses)
and `revit_rpc` / `revit_wire` themselves are exempt from purging.
"""

import builtins
import importlib
import os
import runpy
import site
import sys
import sysconfig

from .utils import ensure_valid_std_streams

_STARTUP_MODULES = globals().get("_STARTUP_MODULES") or frozenset(sys.modules)
_REGISTERED_DLL_DIRS = globals().get("_REGISTERED_DLL_DIRS") or {}
_REGISTERED_DEP_SITE_DIRS = globals().get("_REGISTERED_DEP_SITE_DIRS") or set()


def _is_cached_deps_site_packages(norm_path):
    """Return True if `norm_path` is a staged `<cache_root>/deps/<hash>/site-packages` directory."""
    parts = [p.lower() for p in os.path.normpath(norm_path).split(os.sep) if p]
    return len(parts) >= 3 and parts[-1] in ("site-packages", "dist-packages") and parts[-3] == "deps"


def _installed_dirs():
    """Directories that hold Python's own stdlib and installed packages."""
    dirs = set()
    paths = sysconfig.get_paths()
    for key in ("purelib", "platlib", "stdlib", "platstdlib"):
        if key in paths:
            dirs.add(os.path.normcase(os.path.abspath(paths[key])))
    try:
        dirs.update(os.path.normcase(os.path.abspath(p)) for p in site.getsitepackages())
    except Exception:
        pass
    return tuple(dirs)


_INSTALLED_DIRS = _installed_dirs()


def _is_installed_package(module):
    """Whether `module` lives under the stdlib or a `site-packages` directory."""
    origin = getattr(module, "__file__", None)
    if not origin:
        paths = getattr(module, "__path__", None)
        if paths:
            try:
                origin = next(iter(paths), None)
            except KeyError:
                return False
    if not origin:
        return False

    origin_norm = os.path.normcase(os.path.abspath(origin))
    if origin_norm.startswith(_INSTALLED_DIRS):
        return True

    parts = origin_norm.split(os.sep)
    if "site-packages" in parts or "dist-packages" in parts:
        return True

    return False


def _abs(path):
    """Normalise a path, mapping .pyc back to its .py source."""
    p = os.path.abspath(path)
    if p.endswith(".pyc"):
        p = p[:-1]
    return p


def _ensure_sys_path(path):
    """Put the entry file's own directory on sys.path so its siblings resolve."""
    directory = os.path.dirname(path)
    if directory and directory not in sys.path:
        sys.path.insert(0, directory)


def register_paths(paths):
    """Register additional project or site-packages directories on `sys.path`, pruning stale cached wheelhouses."""
    if not paths:
        return

    incoming_norm = {
        os.path.normcase(os.path.abspath(p))
        for p in paths
        if p and os.path.isdir(os.path.abspath(p))
    }
    incoming_dep_dirs = {p for p in incoming_norm if _is_cached_deps_site_packages(p)}
    if incoming_dep_dirs or _REGISTERED_DEP_SITE_DIRS:
        stale_dep_dirs = {
            p
            for p in list(_REGISTERED_DEP_SITE_DIRS)
            if p not in incoming_norm
        }
        if stale_dep_dirs:
            sys.path[:] = [
                existing
                for existing in sys.path
                if os.path.normcase(os.path.abspath(existing)) not in stale_dep_dirs
            ]
            _REGISTERED_DEP_SITE_DIRS.difference_update(stale_dep_dirs)

    for raw_path in reversed(paths):
        if not raw_path:
            continue
        norm_path = os.path.abspath(raw_path)
        if not os.path.isdir(norm_path):
            continue
        norm_key = os.path.normcase(norm_path)
        if _is_cached_deps_site_packages(norm_path):
            _REGISTERED_DEP_SITE_DIRS.add(norm_key)
        if os.path.basename(norm_path).lower() in ("site-packages", "dist-packages"):
            site.addsitedir(norm_path)
            if hasattr(os, "add_dll_directory"):
                for root, dirs, _ in os.walk(norm_path):
                    for d in dirs:
                        if d.endswith(".libs"):
                            dll_dir = os.path.join(root, d)
                            dll_key = os.path.normcase(os.path.abspath(dll_dir))
                            if dll_key not in _REGISTERED_DLL_DIRS:
                                try:
                                    _REGISTERED_DLL_DIRS[dll_key] = os.add_dll_directory(dll_dir)
                                except Exception:
                                    pass
        while norm_path in sys.path:
            sys.path.remove(norm_path)
        sys.path.insert(0, norm_path)


def _resolve_package_context(path):
    """Determine `(import_root, pkg_name)` if `path` resides inside a Python package (has `__init__.py`)."""
    pkg_parts = []
    cur_dir = os.path.dirname(path)
    while os.path.isfile(os.path.join(cur_dir, "__init__.py")):
        pkg_parts.append(os.path.basename(cur_dir))
        parent = os.path.dirname(cur_dir)
        if parent == cur_dir:
            break
        cur_dir = parent

    if not pkg_parts:
        return None, None

    pkg_parts.reverse()
    return cur_dir, ".".join(pkg_parts)


def purge_user_modules():
    """Drop every purgeable user module imported since server startup."""
    to_purge = []
    for name in [n for n in sys.modules if n not in _STARTUP_MODULES]:
        if (
            name in ("revit_rpc", "revit_wire", "revit_da_runner")
            or name.startswith("revit_rpc.")
            or name.startswith("revit_wire.")
            or name.startswith("revit_da_runner.")
        ):
            continue
        module = sys.modules.get(name)
        if module is not None and _is_installed_package(module):
            continue
        to_purge.append(name)

    for name in reversed(to_purge):
        module = sys.modules.pop(name, None)
        if module is None:
            continue
        cached = getattr(module, "__cached__", None)
        if cached:
            try:
                os.remove(cached)
            except OSError:
                pass


def run_as_main(filename, argv=None, cwd=None):
    """
    Purge user modules and execute `filename` as `__main__` in a fresh namespace.
    Populates `sys.argv` with `argv` (or `[filename]`) and returns the `result` global if set.
    """
    ensure_valid_std_streams()
    purge_user_modules()
    path = _abs(filename)
    import_root, pkg_name = _resolve_package_context(path)

    if pkg_name is not None:
        if import_root and import_root not in sys.path:
            sys.path.insert(0, import_root)
        _ensure_sys_path(path)
        importlib.import_module(pkg_name)
    else:
        _ensure_sys_path(path)

    with open(path, "r", encoding="utf-8") as fh:
        source = fh.read()

    namespace = {
        "__name__": "__main__",
        "__file__": path,
        "__package__": pkg_name,
        "__builtins__": builtins,
    }

    old_argv = sys.argv[:]
    old_cwd = os.getcwd()
    sys.argv = list(argv) if argv is not None else [path]

    try:
        if cwd and os.path.isdir(cwd):
            os.chdir(cwd)
        try:
            exec(compile(source, path, "exec"), namespace)
        except SystemExit as exc:
            if exc.code not in (None, 0):
                if not isinstance(exc.code, int):
                    sys.stderr.write(f"{exc.code}\n")
                raise
    finally:
        sys.argv = old_argv
        try:
            os.chdir(old_cwd)
        except OSError:
            pass

    return namespace.get("result")


def run_named_module(module_name, cli_args=None, cwd=None):
    """
    Purge user modules and execute an importable module (`module_name`) as `__main__` via `runpy`.
    Returns an integer exit code (`0` on success, non-zero if `SystemExit` was raised with an error code).
    """
    ensure_valid_std_streams()
    purge_user_modules()

    old_argv = sys.argv[:]
    old_cwd = os.getcwd()
    sys.argv = [module_name] + list(cli_args or [])

    try:
        if cwd and os.path.isdir(cwd):
            os.chdir(cwd)
        try:
            runpy.run_module(module_name, run_name="__main__", alter_sys=True)
            return 0
        except SystemExit as exc:
            if exc.code is None or exc.code == 0:
                return 0
            if isinstance(exc.code, int):
                return int(exc.code)
            sys.stderr.write(f"{exc.code}\n")
            return 1
    finally:
        sys.argv = old_argv
        try:
            os.chdir(old_cwd)
        except OSError:
            pass

