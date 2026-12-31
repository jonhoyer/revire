"""
Shared packaging, target resolution, GitHub repository caching, content-addressed
manifest hashing, repository bootstrapper generation, and ABI wheelhouse builder
for `revit-rpc` and `revit-da-runner`.
"""
import base64
import hashlib
import importlib.metadata
import importlib.util
import io
import json
import os
import re
import shutil
import site
import subprocess
import sys
import sysconfig
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None


_SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "node_modules",
    ".vs",
    "bin",
    "obj",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".revit-rpc",
    ".revit-wire",
    "build",
    "dist",
}

_SECRET_DIRS = {
    ".aws",
    ".ssh",
    ".gnupg",
    ".azure",
    ".kube",
    ".docker",
}

_ROUTINE_SKIP_FILES = {
    ".revire_complete",
    ".revit-rpc.sig",
    ".ds_store",
    "thumbs.db",
}

_ROUTINE_SKIP_EXTENSIONS = (".pyc", ".pyo", ".pyd", ".rvt", ".rfa", ".rte")

_SECRET_EXACT_FILES = {
    ".env",
    "credentials.json",
    "local.settings.json",
    ".token_cache.json",
    "token_cache.json",
    ".entra_token_cache.json",
    "entra_token_cache.json",
    ".pypirc",
    ".npmrc",
    ".netrc",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}

_SAFE_ENV_TEMPLATES = {
    ".env.example",
    ".env.sample",
    ".env.template",
}

_SECRET_EXTENSIONS = (".local.json", ".pem", ".key", ".pfx", ".p12", ".kdbx")

_TOKEN_CACHE_PATTERN = re.compile(r"^\.?token_cache_[a-z0-9._-]+\.json$")
_BARE_PKG_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")

_INTERNAL_PACKAGES = {"revit-rpc", "revit-wire", "revit-da-runner"}
_PACKAGING_TOOLS = {"pip", "setuptools", "wheel", "distribute"}


def _is_routine_skipped_file(fname):
    low = fname.lower()
    return low in _ROUTINE_SKIP_FILES or low.endswith(_ROUTINE_SKIP_EXTENSIONS)


def _is_secret_skipped_file(fname):
    low = fname.lower()
    if low in _SECRET_EXACT_FILES:
        return True
    if low.startswith(".env.") and low not in _SAFE_ENV_TEMPLATES:
        return True
    if low.endswith(_SECRET_EXTENSIONS):
        return True
    if _TOKEN_CACHE_PATTERN.match(low):
        return True
    return False


def _is_skipped_project_file(fname):
    """Return True if `fname` is excluded from packaged project archives and RPC manifests."""
    return _is_routine_skipped_file(fname) or _is_secret_skipped_file(fname)


def is_within_project_root(project_root, candidate_path):
    """Return True if `candidate_path` resolves (following symlinks and Windows junctions) inside `project_root`."""
    try:
        root_real = os.path.realpath(os.path.abspath(project_root))
        cand_real = os.path.realpath(os.path.abspath(candidate_path))
        common = os.path.commonpath([root_real, cand_real])
    except (OSError, ValueError):
        return False
    return os.path.normcase(common) == os.path.normcase(root_real)


def get_cache_root(override=None):
    """Return the persistent local cache root directory for `revit-wire`."""
    if override:
        root = os.path.abspath(override)
    elif os.environ.get("REVIT_WIRE_CACHE_DIR"):
        root = os.path.abspath(os.environ["REVIT_WIRE_CACHE_DIR"])
    elif sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        root = os.path.join(base, "revit-wire", "cache")
    elif sys.platform == "darwin":
        root = os.path.expanduser("~/Library/Caches/revit-wire")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
        root = os.path.join(base, "revit-wire")
    os.makedirs(root, exist_ok=True)
    return root


class ResolvedTarget:
    """Resolved execution target for a Python script, package directory, GitHub repo, or `-m` CLI module."""

    def __init__(
        self,
        entry_file=None,
        project_root=None,
        sys_paths=None,
        module_name=None,
        dependencies=None,
        is_github=False,
    ):
        self.entry_file = os.path.abspath(entry_file) if entry_file else None
        self.project_root = os.path.abspath(project_root) if project_root else None
        self.sys_paths = [os.path.abspath(p) for p in (sys_paths or [])]
        self.module_name = module_name
        self.dependencies = list(dependencies or [])
        self.is_github = bool(is_github)


def is_valid_module_name(name):
    """Return True if `name` is a valid dotted Python module identifier (e.g. `pytest` or `pkg.sub`)."""
    if not name or not isinstance(name, str):
        return False
    parts = name.split(".")
    return all(part.isidentifier() for part in parts)


def _strip_toml_comments(text):
    """Strip # comments outside quoted strings."""
    out = []
    in_quote = None
    escape = False
    for ch in text:
        if escape:
            out.append(ch)
            escape = False
            continue
        if ch == "\\" and in_quote == '"':
            out.append(ch)
            escape = True
            continue
        if in_quote:
            out.append(ch)
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
                out.append(ch)
            elif ch == "#":
                break
            else:
                out.append(ch)
    return "".join(out)


def _fallback_parse_pyproject(text):
    """Minimal fallback parser for `[project]` name and dependencies on Python < 3.11 without tomli."""
    lines = [_strip_toml_comments(line).strip() for line in text.splitlines()]
    in_project = False
    project = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line:
            i += 1
            continue
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            i += 1
            continue
        if in_project and "=" in line:
            key, val = [p.strip() for p in line.split("=", 1)]
            if key == "name":
                m = re.match(r'^["\']([^"\']+)["\']', val)
                if m:
                    project["name"] = m.group(1)
            elif key == "dependencies":
                buf = val
                while "]" not in buf and i + 1 < len(lines):
                    i += 1
                    buf += " " + lines[i]
                items = re.findall(r'"([^"]+)"|\'([^\']+)\'', buf)
                project["dependencies"] = [a or b for a, b in items if (a or b)]
        i += 1
    return {"project": project}


def parse_pyproject_text(text):
    """Parse `pyproject.toml` content string and return `(project_name, dependencies_list)`."""
    if not text:
        return None, []
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except Exception:
            data = _fallback_parse_pyproject(text)
    else:
        data = _fallback_parse_pyproject(text)

    project = data.get("project") or {}
    name = project.get("name")
    raw_deps = project.get("dependencies") or []

    filtered_deps = []
    for dep in raw_deps:
        pkg_name = re.split(r"[<>=!~;\[\s@]", dep, maxsplit=1)[0].strip().lower().replace("_", "-")
        if pkg_name and pkg_name not in _INTERNAL_PACKAGES:
            filtered_deps.append(dep.strip())

    return name, filtered_deps


def parse_pyproject(pyproject_path):
    """Parse `pyproject.toml` file and return `(project_name, dependencies_list)`."""
    if not pyproject_path or not os.path.isfile(pyproject_path):
        return None, []
    with open(pyproject_path, "rb") as fh:
        raw = fh.read().decode("utf-8", errors="replace")
    return parse_pyproject_text(raw)


LOCKFILE_NAME = "requirements.lock"


def parse_requirements_txt(content_str):
    """Parse dependencies from a `requirements.txt` or `requirements.lock` string, skipping comments, blank lines, `--hash`, and pip options."""
    if not content_str:
        return []
    merged_lines = []
    buf = ""
    for raw in content_str.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            if buf:
                merged_lines.append(buf.strip())
                buf = ""
            continue
        if " #" in stripped:
            stripped = stripped.split(" #", 1)[0].strip()
        if stripped.endswith("\\"):
            buf += stripped[:-1].rstrip() + " "
        else:
            buf += stripped
            merged_lines.append(buf.strip())
            buf = ""
    if buf:
        merged_lines.append(buf.strip())

    deps = []
    for line in merged_lines:
        if not line or line.startswith("-"):
            continue
        # Strip trailing `--hash=sha256:...` tokens from hash-locked requirement lines
        spec_part = re.split(r"\s+--hash(?:=|\s+)", line, maxsplit=1)[0].strip()
        if not spec_part or spec_part.startswith("-"):
            continue
        pkg_name = re.split(r"[<>=!~;\[\s@]", spec_part, maxsplit=1)[0].strip().lower().replace("_", "-")
        if pkg_name and pkg_name not in _INTERNAL_PACKAGES:
            deps.append(spec_part)
    return deps


def split_bare_comma_shorthand(value):
    """
    Expand comma shorthand (e.g. `'openpyxl,pillow'`) ONLY when every comma-separated
    token is a bare package name without version specifiers, extras, markers, or URLs.
    Otherwise preserve `value` intact as a single PEP 508 requirement string.
    """
    if not value or not isinstance(value, str):
        return []
    expanded = []
    for raw_line in re.split(r"\n+", value):
        s = raw_line.strip()
        if not s:
            continue
        if "," in s:
            parts = [p.strip() for p in s.split(",")]
            if len(parts) >= 2 and all(p and _BARE_PKG_NAME_RE.match(p) for p in parts):
                expanded.extend(parts)
                continue
        expanded.append(s)
    return expanded


def normalize_dependency_list(dependencies):
    """
    Normalize pip requirement specs into a deduplicated list.
    String inputs support newline separation and bare-package comma shorthand (`'a,b'`).
    List/tuple inputs preserve each element as a single requirement string (including
    extras, version ranges, quoted markers, and direct URLs containing commas).
    """
    if not dependencies:
        return []
    if isinstance(dependencies, str):
        items = split_bare_comma_shorthand(dependencies)
    else:
        items = list(dependencies)

    normalized = []
    seen = set()
    for item in items:
        if not item:
            continue
        cleaned = str(item).strip()
        if not cleaned or cleaned.startswith("#") or cleaned.startswith("-"):
            continue
        pkg_name = re.split(r"[<>=!~;\[\s@]", cleaned, maxsplit=1)[0].strip().lower().replace("_", "-")
        if pkg_name in _INTERNAL_PACKAGES:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(cleaned)
    return normalized


def discover_project_lockfile(directory):
    """Return the absolute path to `<directory>/requirements.lock` if present, else `None`."""
    if not directory or not os.path.isdir(directory):
        return None
    lock_path = os.path.join(directory, LOCKFILE_NAME)
    return os.path.abspath(lock_path) if os.path.isfile(lock_path) else None


def discover_project_dependencies(directory):
    """Discover dependencies from `pyproject.toml`, `requirements.txt`, or `requirements.lock` in `directory`."""
    if not directory or not os.path.isdir(directory):
        return []
    deps = []
    pyproject_path = os.path.join(directory, "pyproject.toml")
    if os.path.isfile(pyproject_path):
        _, pyproj_deps = parse_pyproject(pyproject_path)
        deps.extend(pyproj_deps)

    req_path = os.path.join(directory, "requirements.txt")
    if os.path.isfile(req_path):
        with open(req_path, "r", encoding="utf-8", errors="replace") as fh:
            deps.extend(parse_requirements_txt(fh.read()))

    if not deps:
        lock_path = discover_project_lockfile(directory)
        if lock_path:
            with open(lock_path, "r", encoding="utf-8", errors="replace") as fh:
                deps.extend(parse_requirements_txt(fh.read()))

    return normalize_dependency_list(deps)


def find_project_root(start_path):
    """Walk upward from `start_path` to find the nearest directory containing `pyproject.toml`, `requirements.lock`, `requirements.txt`, or `pytest.ini`."""
    current = os.path.abspath(start_path)
    if os.path.isfile(current):
        current = os.path.dirname(current)

    first_marker_dir = None
    while True:
        if os.path.isfile(os.path.join(current, "pyproject.toml")):
            return current
        if first_marker_dir is None and (
            os.path.isfile(os.path.join(current, LOCKFILE_NAME))
            or os.path.isfile(os.path.join(current, "requirements.txt"))
            or os.path.isfile(os.path.join(current, "pytest.ini"))
        ):
            first_marker_dir = current
        parent = os.path.dirname(current)
        if parent == current:
            return first_marker_dir
        current = parent


def find_package_root_parent(entry_file):
    """Walk upward from `entry_file`'s directory while `__init__.py` exists to find the import root."""
    pkg_dir = os.path.dirname(os.path.abspath(entry_file))
    while os.path.isfile(os.path.join(pkg_dir, "__init__.py")):
        parent = os.path.dirname(pkg_dir)
        if parent == pkg_dir:
            break
        pkg_dir = parent
    return pkg_dir


def discover_package_entry(directory, preferred_pkg_name=None):
    """Locate the entry `.py` file (`__main__.py` or `main.py`) inside a package or project directory."""
    direct_main = os.path.join(directory, "__main__.py")
    if os.path.isfile(direct_main):
        return direct_main

    search_bases = [directory]
    src_dir = os.path.join(directory, "src")
    if os.path.isdir(src_dir):
        search_bases.append(src_dir)

    candidates = []
    for base in search_bases:
        try:
            entries = sorted(os.listdir(base))
        except OSError:
            continue
        for entry in entries:
            if entry.startswith(".") or entry in ("tests", "test", "docs", "build", "dist") or entry in _SKIP_DIRS:
                continue
            sub = os.path.join(base, entry)
            if not os.path.isdir(sub):
                continue
            sub_main = os.path.join(sub, "__main__.py")
            if os.path.isfile(sub_main):
                candidates.append((entry, sub_main))

    if candidates:
        if preferred_pkg_name:
            norm_pref = preferred_pkg_name.lower().replace("-", "_")
            for folder_name, path in candidates:
                if folder_name.lower().replace("-", "_") == norm_pref:
                    return path
        return candidates[0][1]

    fallback_main = os.path.join(directory, "main.py")
    if os.path.isfile(fallback_main):
        return fallback_main

    raise FileNotFoundError(
        f"Could not find an entry point (__main__.py or main.py) in '{directory}'."
    )


# ---------------------------------------------------------------------------
# GitHub Repository Resolution & Content-Addressed Caching
# ---------------------------------------------------------------------------


def is_github_url(target):
    """Return True if `target` is an HTTP(S) URL pointing to github.com or raw.githubusercontent.com."""
    if not target or not isinstance(target, str) or "\n" in target or "\r" in target:
        return False
    target_str = target.strip()
    if not target_str.startswith(("https://", "http://")):
        return False
    parsed = urllib.parse.urlparse(target_str)
    host = (parsed.netloc or "").lower()
    return host in ("github.com", "www.github.com", "raw.githubusercontent.com")


def parse_github_url(url):
    """
    Parse a GitHub URL into `(owner, repo, ref, subpath, is_blob)`:
      - https://github.com/owner/repo
      - https://github.com/owner/repo/tree/<ref>[/<subpath>]
      - https://github.com/owner/repo/blob/<ref>/<subpath.py>
      - https://raw.githubusercontent.com/owner/repo/<ref>/<subpath.py>
    """
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/") if p]

    if host == "raw.githubusercontent.com":
        if len(parts) < 4:
            raise ValueError(f"Invalid raw.githubusercontent.com URL: {url}")
        owner, repo, ref = parts[0], parts[1], parts[2]
        subpath = "/".join(parts[3:])
        return owner, repo, ref, subpath, True

    if len(parts) < 2:
        raise ValueError(f"Invalid GitHub repository URL: {url}")

    owner = parts[0]
    repo = parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]

    ref = None
    subpath = ""
    is_blob = False

    if len(parts) >= 4 and parts[2] in ("tree", "blob"):
        is_blob = parts[2] == "blob"
        ref = parts[3]
        subpath = "/".join(parts[4:])
    elif len(parts) > 2:
        subpath = "/".join(parts[2:])

    return owner, repo, ref, subpath, is_blob


def _resolve_github_token(github_token=None):
    """
    Resolve a GitHub token from:
      1. Explicit `github_token` argument
      2. `GITHUB_TOKEN` or `GH_TOKEN` environment variables
      3. Optional OS keychain entry (`keyring` under services `'revire'`, `'revit-rpc'`, `'revit-da-runner'`, key `'GITHUB_TOKEN'`)
      4. Active GitHub CLI session (`gh auth token`), if `gh` is installed and authenticated
    """
    token = (
        github_token
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or ""
    ).strip()
    if token:
        return token

    try:
        import keyring

        for svc in ("revire", "revit-rpc", "revit-da-runner"):
            kr_token = (keyring.get_password(svc, "GITHUB_TOKEN") or "").strip()
            if kr_token:
                return kr_token
    except Exception:
        pass

    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass

    return ""


def _get_github_headers(github_token=None, accept="application/vnd.github+json"):
    token = _resolve_github_token(github_token)
    headers = {
        "Accept": accept,
        "User-Agent": "revire-revit-wire",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def resolve_github_commit_sha(owner, repo, ref=None, github_token=None):
    """Query GitHub API for the current commit SHA of `owner/repo` at `ref` (or default branch)."""
    target_ref = ref or "HEAD"
    api_url = f"https://api.github.com/repos/{owner}/{repo}/commits/{urllib.parse.quote(target_ref, safe='')}"
    req = urllib.request.Request(
        api_url,
        headers=_get_github_headers(github_token, accept="application/vnd.github.sha"),
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            sha = resp.read().decode("utf-8", errors="replace").strip()
            if re.match(r"^[0-9a-fA-F]{7,40}$", sha):
                return sha.lower()
    except Exception:
        pass
    return None


def fetch_github_repo_zip(owner, repo, ref=None, github_token=None):
    """Download a GitHub repository zipball via the GitHub API."""
    ref_part = f"/{urllib.parse.quote(ref, safe='')}" if ref else ""
    api_url = f"https://api.github.com/repos/{owner}/{repo}/zipball{ref_part}"
    req = urllib.request.Request(
        api_url,
        headers=_get_github_headers(github_token),
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise FileNotFoundError(
                f"GitHub repository '{owner}/{repo}' (ref='{ref or 'default'}') was not found (404). "
                "Ensure the repository exists and is public, or authenticate via `gh auth login` / `GITHUB_TOKEN`."
            ) from e
        if e.code in (401, 403):
            err_msg = e.read().decode("utf-8", errors="replace")
            raise PermissionError(
                f"GitHub authentication error ({e.code}) accessing '{owner}/{repo}': {err_msg}. "
                "Ensure `gh auth login` or `GITHUB_TOKEN` has access to this repository."
            ) from e
        raise RuntimeError(f"Failed to download repository '{owner}/{repo}' from GitHub ({e.code})") from e


def _resolve_github_ref_and_sha(owner, repo, ref, subpath, is_blob=False, github_token=None):
    """
    Resolve `(ref, subpath, commit_sha)`, supporting branch/tag names that contain `/`
    (e.g. `https://github.com/owner/repo/tree/proj/tower-a`).
    """
    commit_sha = resolve_github_commit_sha(owner, repo, ref=ref, github_token=github_token)
    if commit_sha or not ref or not subpath:
        return ref, subpath, commit_sha

    sub_parts = [p for p in subpath.split("/") if p]
    max_extend = len(sub_parts) - 1 if is_blob else len(sub_parts)
    for idx in range(1, max_extend + 1):
        cand_ref = f"{ref}/" + "/".join(sub_parts[:idx])
        cand_sha = resolve_github_commit_sha(owner, repo, ref=cand_ref, github_token=github_token)
        if cand_sha:
            return cand_ref, "/".join(sub_parts[idx:]), cand_sha

    return ref, subpath, None


def safe_extract_zip(zf, dest_dir, strip_prefix=""):
    """Safely extract a `zipfile.ZipFile` into `dest_dir`, blocking Zip-Slip path traversal."""
    base_dir = os.path.abspath(dest_dir)
    os.makedirs(base_dir, exist_ok=True)
    for member in zf.infolist():
        rel_name = member.filename
        if strip_prefix and rel_name.startswith(strip_prefix):
            rel_name = rel_name[len(strip_prefix) :]
        if not rel_name:
            continue
        norm_rel = rel_name.replace("\\", "/")
        if norm_rel.startswith("/") or re.match(r"^[A-Za-z]:", norm_rel):
            raise ValueError(f"Unsafe absolute path in zip archive: '{member.filename}'")
        dest_path = os.path.abspath(os.path.join(base_dir, norm_rel.replace("/", os.sep)))
        try:
            common = os.path.commonpath([base_dir, dest_path])
        except ValueError as exc:
            raise ValueError(f"Unsafe path in zip archive: '{member.filename}'") from exc
        if os.path.normcase(common) != os.path.normcase(base_dir):
            raise ValueError(f"Unsafe path traversal in zip archive: '{member.filename}'")
        if member.is_dir() or norm_rel.endswith("/"):
            os.makedirs(dest_path, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with zf.open(member) as src, open(dest_path, "wb") as dst:
                dst.write(src.read())


def fetch_and_cache_github_repo(url, github_token=None, force=False, cache_root=None):
    """
    Download and extract a GitHub repository into `<cache_root>/github/<owner>-<repo>-<sha>/`,
    reusing the cached extraction whenever the commit SHA matches.
    Returns `(repo_dir, target_path, owner, repo, commit_sha)`.
    """
    owner, repo, ref, subpath, is_blob = parse_github_url(url)
    ref, subpath, commit_sha = _resolve_github_ref_and_sha(
        owner,
        repo,
        ref,
        subpath,
        is_blob=is_blob,
        github_token=github_token,
    )

    base_cache = os.path.join(get_cache_root(cache_root), "github")
    os.makedirs(base_cache, exist_ok=True)

    cache_tag = commit_sha or re.sub(r"[^a-zA-Z0-9._-]", "_", ref or "default")
    repo_cache_dir = os.path.join(base_cache, f"{owner}-{repo}-{cache_tag}")
    marker_file = os.path.join(repo_cache_dir, ".revire_complete")

    if force or not commit_sha or not os.path.isfile(marker_file):
        zip_bytes = fetch_github_repo_zip(owner, repo, ref=commit_sha or ref, github_token=github_token)
        if not commit_sha:
            commit_sha = hashlib.sha256(zip_bytes).hexdigest()[:16]
            repo_cache_dir = os.path.join(base_cache, f"{owner}-{repo}-{commit_sha}")
            marker_file = os.path.join(repo_cache_dir, ".revire_complete")

        if force and os.path.isdir(repo_cache_dir):
            shutil.rmtree(repo_cache_dir, ignore_errors=True)

        if not os.path.isfile(marker_file):
            os.makedirs(repo_cache_dir, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                namelist = zf.namelist()
                top_prefix = namelist[0].split("/")[0] + "/" if (namelist and "/" in namelist[0]) else ""
                safe_extract_zip(zf, repo_cache_dir, strip_prefix=top_prefix)
            with open(marker_file, "w", encoding="utf-8") as mf:
                mf.write(commit_sha or "ok")

    target_path = (
        os.path.join(repo_cache_dir, subpath.replace("/", os.sep))
        if subpath
        else repo_cache_dir
    )
    if not os.path.exists(target_path):
        raise FileNotFoundError(
            f"Path '{subpath}' not found inside GitHub repository '{owner}/{repo}'."
        )
    return repo_cache_dir, target_path, owner, repo, commit_sha


# ---------------------------------------------------------------------------
# Forgejo / Gitea Repository Resolution & Content-Addressed Caching
# ---------------------------------------------------------------------------


def get_configured_forgejo_hosts(extra_hosts=None):
    """Return normalized lowercase `host[:port]` strings configured via `REVIT_WIRE_FORGEJO_HOSTS` and `extra_hosts`."""
    hosts = set()
    raw_env = os.environ.get("REVIT_WIRE_FORGEJO_HOSTS") or os.environ.get("REVIT_WIRE_GITEA_HOSTS") or ""
    for entry in raw_env.split(","):
        cleaned = entry.strip().lower().rstrip("/")
        if cleaned.startswith(("https://", "http://")):
            cleaned = (urllib.parse.urlparse(cleaned).netloc or "").lower()
        if cleaned:
            hosts.add(cleaned)
    for entry in extra_hosts or ():
        cleaned = str(entry or "").strip().lower().rstrip("/")
        if cleaned.startswith(("https://", "http://")):
            cleaned = (urllib.parse.urlparse(cleaned).netloc or "").lower()
        if cleaned:
            hosts.add(cleaned)
    return hosts


def is_forgejo_url(target, extra_hosts=None):
    """
    Return True if `target` is an HTTP(S) URL pointing to a configured Forgejo/Gitea host
    or using Forgejo/Gitea repository path conventions (`/src/branch/`, `/src/tag/`, `/src/commit/`, `/raw/branch/`).
    """
    if not target or not isinstance(target, str) or "\n" in target or "\r" in target:
        return False
    target_str = target.strip()
    if not target_str.startswith(("https://", "http://")) or is_github_url(target_str):
        return False
    parsed = urllib.parse.urlparse(target_str)
    host = (parsed.netloc or "").lower()
    if not host:
        return False
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        return False
    if host in get_configured_forgejo_hosts(extra_hosts=extra_hosts):
        return True
    if len(parts) >= 4 and parts[2] in ("src", "raw") and parts[3] in ("branch", "tag", "commit"):
        return True
    return False


def is_git_repo_url(target, extra_forgejo_hosts=None):
    """Return True if `target` is a GitHub or Forgejo/Gitea HTTP(S) repository URL."""
    return is_github_url(target) or is_forgejo_url(target, extra_hosts=extra_forgejo_hosts)


def parse_forgejo_url(url):
    """
    Parse a Forgejo/Gitea URL into `(base_origin, owner, repo, ref, subpath, is_blob)`:
      - https://forgejo.example/owner/repo
      - https://forgejo.example/owner/repo/src/branch/<ref>[/<subpath>]
      - https://forgejo.example/owner/repo/src/tag/<ref>[/<subpath>]
      - https://forgejo.example/owner/repo/src/commit/<sha>[/<subpath>]
      - https://forgejo.example/owner/repo/raw/branch/<ref>/<subpath.py>
    """
    parsed = urllib.parse.urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid Forgejo/Gitea repository URL: {url}")
    base_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"Invalid Forgejo/Gitea repository URL: {url}")

    owner = parts[0]
    repo = parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]

    ref = None
    subpath = ""
    is_blob = False

    if len(parts) >= 4 and parts[2] in ("src", "raw") and parts[3] in ("branch", "tag", "commit"):
        is_blob = parts[2] == "raw"
        if len(parts) >= 5:
            ref = parts[4]
            subpath = "/".join(parts[5:])
    elif len(parts) >= 4 and parts[2] in ("tree", "blob"):
        is_blob = parts[2] == "blob"
        ref = parts[3]
        subpath = "/".join(parts[4:])
    elif len(parts) > 2:
        subpath = "/".join(parts[2:])

    return base_origin, owner, repo, ref, subpath, is_blob


def _resolve_forgejo_token(forgejo_token=None):
    token = (
        forgejo_token
        or os.environ.get("FORGEJO_TOKEN")
        or os.environ.get("GITEA_TOKEN")
        or ""
    ).strip()
    if token:
        return token
    try:
        import keyring

        for svc in ("revire", "revit-rpc", "revit-da-runner"):
            for key_name in ("FORGEJO_TOKEN", "GITEA_TOKEN"):
                kr_token = (keyring.get_password(svc, key_name) or "").strip()
                if kr_token:
                    return kr_token
    except Exception:
        pass
    return ""


def _get_forgejo_headers(forgejo_token=None, accept="application/json"):
    token = _resolve_forgejo_token(forgejo_token)
    headers = {
        "Accept": accept,
        "User-Agent": "revire-revit-wire",
    }
    if token:
        headers["Authorization"] = f"token {token}"
    return headers


def resolve_forgejo_commit_sha(base_origin, owner, repo, ref=None, forgejo_token=None):
    """Query Forgejo/Gitea API v1 for the commit SHA of `owner/repo` at `ref` (or default branch)."""
    origin = base_origin.rstrip("/")
    target_ref = ref
    if not target_ref:
        repo_url = f"{origin}/api/v1/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
        req = urllib.request.Request(repo_url, headers=_get_forgejo_headers(forgejo_token), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                meta = json.loads(resp.read().decode("utf-8", errors="replace"))
                target_ref = meta.get("default_branch") or "main"
        except Exception:
            target_ref = "main"

    api_url = (
        f"{origin}/api/v1/repos/{urllib.parse.quote(owner, safe='')}/"
        f"{urllib.parse.quote(repo, safe='')}/git/commits/{urllib.parse.quote(target_ref, safe='')}"
    )
    req = urllib.request.Request(api_url, headers=_get_forgejo_headers(forgejo_token), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            sha = str(data.get("sha") or "").strip()
            if re.match(r"^[0-9a-fA-F]{7,40}$", sha):
                return sha.lower()
    except Exception:
        pass
    return None


def fetch_forgejo_repo_zip(base_origin, owner, repo, ref=None, forgejo_token=None):
    """Download a Forgejo/Gitea repository zip archive via `/api/v1/repos/{owner}/{repo}/archive/{ref}.zip`."""
    origin = base_origin.rstrip("/")
    archive_ref = urllib.parse.quote(ref or "HEAD", safe="")
    api_url = (
        f"{origin}/api/v1/repos/{urllib.parse.quote(owner, safe='')}/"
        f"{urllib.parse.quote(repo, safe='')}/archive/{archive_ref}.zip"
    )
    req = urllib.request.Request(
        api_url,
        headers=_get_forgejo_headers(forgejo_token, accept="application/zip, */*"),
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise FileNotFoundError(
                f"Forgejo/Gitea repository '{owner}/{repo}' (ref='{ref or 'HEAD'}') was not found at '{origin}' (404)."
            ) from e
        if e.code in (401, 403):
            raise PermissionError(
                f"Forgejo/Gitea authentication error ({e.code}) accessing '{owner}/{repo}' at '{origin}'. "
                "Set FORGEJO_TOKEN if the repository is private."
            ) from e
        raise RuntimeError(
            f"Failed to download repository '{owner}/{repo}' from '{origin}' ({e.code})"
        ) from e


def _resolve_forgejo_ref_and_sha(base_origin, owner, repo, ref, subpath, is_blob=False, forgejo_token=None):
    commit_sha = resolve_forgejo_commit_sha(
        base_origin, owner, repo, ref=ref, forgejo_token=forgejo_token
    )
    if commit_sha or not ref or not subpath:
        return ref, subpath, commit_sha

    sub_parts = [p for p in subpath.split("/") if p]
    max_extend = len(sub_parts) - 1 if is_blob else len(sub_parts)
    for idx in range(1, max_extend + 1):
        cand_ref = f"{ref}/" + "/".join(sub_parts[:idx])
        cand_sha = resolve_forgejo_commit_sha(
            base_origin, owner, repo, ref=cand_ref, forgejo_token=forgejo_token
        )
        if cand_sha:
            return cand_ref, "/".join(sub_parts[idx:]), cand_sha

    return ref, subpath, None


def fetch_and_cache_forgejo_repo(url, forgejo_token=None, force=False, cache_root=None):
    """
    Download and extract a Forgejo/Gitea repository into `<cache_root>/forgejo/<host>-<owner>-<repo>-<sha>/`,
    reusing the cached extraction whenever the commit SHA matches.
    Returns `(repo_dir, target_path, owner, repo, commit_sha)`.
    """
    base_origin, owner, repo, ref, subpath, is_blob = parse_forgejo_url(url)
    ref, subpath, commit_sha = _resolve_forgejo_ref_and_sha(
        base_origin,
        owner,
        repo,
        ref,
        subpath,
        is_blob=is_blob,
        forgejo_token=forgejo_token,
    )

    host_slug = re.sub(r"[^a-zA-Z0-9._-]", "_", urllib.parse.urlparse(base_origin).netloc.lower())
    base_cache = os.path.join(get_cache_root(cache_root), "forgejo")
    os.makedirs(base_cache, exist_ok=True)

    cache_tag = commit_sha or re.sub(r"[^a-zA-Z0-9._-]", "_", ref or "default")
    repo_cache_dir = os.path.join(base_cache, f"{host_slug}-{owner}-{repo}-{cache_tag}")
    marker_file = os.path.join(repo_cache_dir, ".revire_complete")

    if force or not commit_sha or not os.path.isfile(marker_file):
        zip_bytes = fetch_forgejo_repo_zip(
            base_origin, owner, repo, ref=commit_sha or ref, forgejo_token=forgejo_token
        )
        if not commit_sha:
            commit_sha = hashlib.sha256(zip_bytes).hexdigest()[:16]
            repo_cache_dir = os.path.join(base_cache, f"{host_slug}-{owner}-{repo}-{commit_sha}")
            marker_file = os.path.join(repo_cache_dir, ".revire_complete")

        if force and os.path.isdir(repo_cache_dir):
            shutil.rmtree(repo_cache_dir, ignore_errors=True)

        if not os.path.isfile(marker_file):
            os.makedirs(repo_cache_dir, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                namelist = [n for n in zf.namelist() if n]
                top_prefix = ""
                if namelist and all("/" in n for n in namelist):
                    roots = {n.split("/", 1)[0] for n in namelist}
                    if len(roots) == 1:
                        top_prefix = next(iter(roots)) + "/"
                elif namelist and "/" in namelist[0]:
                    cand_prefix = namelist[0].split("/", 1)[0] + "/"
                    if all(n.startswith(cand_prefix) for n in namelist):
                        top_prefix = cand_prefix
                safe_extract_zip(zf, repo_cache_dir, strip_prefix=top_prefix)
            with open(marker_file, "w", encoding="utf-8") as mf:
                mf.write(commit_sha or "ok")

    target_path = (
        os.path.join(repo_cache_dir, subpath.replace("/", os.sep))
        if subpath
        else repo_cache_dir
    )
    if not os.path.exists(target_path):
        raise FileNotFoundError(
            f"Path '{subpath}' not found inside Forgejo/Gitea repository '{owner}/{repo}'."
        )
    return repo_cache_dir, target_path, owner, repo, commit_sha


# ---------------------------------------------------------------------------
# Unified Target Resolution
# ---------------------------------------------------------------------------


def _find_project_root_from_cli_args(cli_args):
    """Inspect `cli_args` for any existing file/folder path on disk to locate the target project root."""
    for arg in cli_args or []:
        if not arg or arg.startswith("-"):
            continue
        candidate = arg.split("::", 1)[0]
        try:
            if os.path.exists(candidate):
                root = find_project_root(candidate)
                if root:
                    return root
                return (
                    os.path.dirname(os.path.abspath(candidate))
                    if os.path.isfile(candidate)
                    else os.path.abspath(candidate)
                )
        except OSError:
            continue
    return find_project_root(os.getcwd()) or os.getcwd()


def resolve_target(
    target,
    cli_args=None,
    is_module=False,
    github_token=None,
    force_cache=False,
    cache_root=None,
    forgejo_token=None,
    forgejo_hosts=None,
):
    """
    Resolve an execution target into a `ResolvedTarget`:
      - When `is_module=True`: resolves an installed dotted module name (e.g. `pytest`)
      - When `target` is a GitHub or Forgejo/Gitea URL: downloads/caches the repo and resolves its entry point
      - When `target` is a local `.py` file or directory: resolves its entry point and sys.path
    Raises `FileNotFoundError` if a path target does not exist on disk.
    """
    if not target or not isinstance(target, str):
        raise ValueError("Execution target must be a non-empty string.")

    if is_module:
        if not is_valid_module_name(target):
            raise ValueError(f"Invalid Python module name for -m: '{target}'")
        project_root = _find_project_root_from_cli_args(cli_args)
        sys_paths = []
        if project_root:
            src_dir = os.path.join(project_root, "src")
            if os.path.isdir(src_dir):
                sys_paths.append(src_dir)
            sys_paths.append(project_root)
        cwd = os.getcwd()
        if cwd not in sys_paths:
            sys_paths.append(cwd)
        deps = discover_project_dependencies(project_root) if project_root else []
        return ResolvedTarget(
            entry_file=None,
            project_root=project_root,
            sys_paths=sys_paths,
            module_name=target,
            dependencies=deps,
            is_github=False,
        )

    is_gh = False
    repo_root_override = None
    if is_github_url(target):
        is_gh = True
        repo_root_override, abs_path, _, _, _ = fetch_and_cache_github_repo(
            target,
            github_token=github_token,
            force=force_cache,
            cache_root=cache_root,
        )
    elif is_forgejo_url(target, extra_hosts=forgejo_hosts):
        is_gh = True
        repo_root_override, abs_path, _, _, _ = fetch_and_cache_forgejo_repo(
            target,
            forgejo_token=forgejo_token or github_token,
            force=force_cache,
            cache_root=cache_root,
        )
    else:
        abs_path = os.path.abspath(target)

    if not os.path.exists(abs_path):
        raise FileNotFoundError(f"Target path not found: '{target}'")

    project_root = find_project_root(abs_path) or repo_root_override
    preferred_name = None
    if project_root:
        preferred_name, _ = parse_pyproject(os.path.join(project_root, "pyproject.toml"))

    if os.path.isfile(abs_path):
        entry_file = abs_path
    elif os.path.isdir(abs_path):
        entry_file = discover_package_entry(abs_path, preferred_pkg_name=preferred_name)
    else:
        raise FileNotFoundError(f"Unsupported target path: '{target}'")

    if project_root is None:
        project_root = find_project_root(entry_file) or (
            abs_path if os.path.isdir(abs_path) else os.path.dirname(abs_path)
        )

    pkg_root_parent = find_package_root_parent(entry_file)
    sys_paths = []
    if project_root:
        src_dir = os.path.join(project_root, "src")
        if os.path.isdir(src_dir):
            sys_paths.append(src_dir)
    for p in (pkg_root_parent, project_root):
        if p and p not in sys_paths:
            sys_paths.append(p)

    deps = discover_project_dependencies(project_root)
    if os.path.isdir(abs_path) and abs_path != project_root:
        for d in discover_project_dependencies(abs_path):
            if d not in deps:
                deps.append(d)

    return ResolvedTarget(
        entry_file=entry_file,
        project_root=project_root,
        sys_paths=sys_paths,
        module_name=None,
        dependencies=deps,
        is_github=is_gh,
    )


# ---------------------------------------------------------------------------
# Content-Addressed File Manifest & Zip Packaging
# ---------------------------------------------------------------------------


def iter_project_files(directory):
    """
    Yield `(rel_posix_path, abs_path)` for all packageable source files inside `directory`.
    Prunes credential directories, skips secret/credential files (printing one summary line
    to `stderr`), and rejects symlinks/junctions resolving outside `directory`.
    """
    base = os.path.abspath(directory)
    skipped_notices = []

    for root, dirs, files in os.walk(base, followlinks=False):
        kept_dirs = []
        for d in sorted(dirs):
            low_d = d.lower()
            if d in _SKIP_DIRS or low_d in _SKIP_DIRS or low_d.endswith(".egg-info"):
                continue
            sub_full = os.path.join(root, d)
            rel_dir = os.path.relpath(sub_full, base).replace("\\", "/")
            if low_d in _SECRET_DIRS:
                skipped_notices.append(f"{rel_dir}/")
                continue
            if not is_within_project_root(base, sub_full):
                skipped_notices.append(f"{rel_dir}/ (outside project root)")
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fname in sorted(files):
            full_path = os.path.join(root, fname)
            rel_path = os.path.relpath(full_path, base).replace("\\", "/")
            if _is_skipped_project_file(fname):
                if _is_secret_skipped_file(fname):
                    skipped_notices.append(rel_path)
                continue
            if not is_within_project_root(base, full_path):
                skipped_notices.append(f"{rel_path} (outside project root)")
                continue
            yield rel_path, full_path

    if skipped_notices:
        print(
            f"WARNING: Excluded {len(skipped_notices)} sensitive or external path(s) from project bundle: {', '.join(skipped_notices)}",
            file=sys.stderr,
        )


def compute_file_sha256(file_path):
    """Compute the SHA-256 hex digest of a file on disk."""
    h = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_project_manifest(directory):
    """
    Compute a content-addressed file manifest `{rel_posix_path: sha256_hex}`
    for all source files in `directory`.
    """
    manifest = {}
    for rel_path, full_path in iter_project_files(directory):
        manifest[rel_path] = compute_file_sha256(full_path)
    return manifest


def compute_manifest_hash(manifest):
    """Compute a single deterministic SHA-256 digest representing an entire `{rel_path: sha256}` manifest."""
    payload = json.dumps(sorted(manifest.items()), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def zip_project_directory(directory, arc_prefix=""):
    """Create an in-memory `.zip` archive of `directory` (with optional `arc_prefix/`)."""
    prefix = arc_prefix.strip("/") + "/" if arc_prefix and arc_prefix.strip("/") else ""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel_path, full_path in iter_project_files(directory):
            zf.write(full_path, arcname=f"{prefix}{rel_path}")
    return buf.getvalue()


def _find_local_sibling_modules(source, entry_dir, entry_file):
    """Return paths of any local `.py` files in `entry_dir` directly imported by `source`."""
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    cand_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                cand_names.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                cand_names.add(node.module.split(".", 1)[0])

    siblings = []
    abs_entry = os.path.abspath(entry_file)
    for mod_name in sorted(cand_names):
        py_cand = os.path.abspath(os.path.join(entry_dir, f"{mod_name}.py"))
        if (
            py_cand != abs_entry
            and os.path.isfile(py_cand)
            and not _is_secret_skipped_file(os.path.basename(py_cand))
            and is_within_project_root(entry_dir, py_cand)
        ):
            siblings.append(py_cand)
    return siblings


def build_repo_bootstrapper(zip_bytes, entry_point_rel, cli_args=None):
    """
    Generate a standalone Python bootstrapper containing the base64-encoded project zip archive.
    Inside Design Automation (or headless execution), the bootstrapper:
      1. Unpacks the archive into `./_repo` (with Zip-Slip path containment verification)
      2. Sets up `sys.path` (`_repo/`, `_repo/src/`, and package parent root)
      3. Extracts and registers `./dependencies.zip` if present
      4. Populates `sys.argv = [entry_path, *cli_args]`
      5. Resolves `__package__` so both `from my_pkg import ...` and `from . import ...` work identically to `revit-rpc`
      6. Executes the entry point in `main_globals` so `doc`, `app`, `files`, and `result` are preserved.
    """
    b64_str = base64.b64encode(zip_bytes).decode("ascii")
    argv_tail = list(cli_args or [])
    bootstrapper = f'''# revit-wire Universal Repository Bootstrapper
# Target Entry Point: {entry_point_rel}
import base64
import importlib
import io
import os
import sys
import zipfile

_REPO_ZIP_B64 = b"{b64_str}"
_CLI_ARGS = {argv_tail!r}

def _safe_unpack(zf, dest_root):
    base = os.path.abspath(dest_root)
    os.makedirs(base, exist_ok=True)
    for member in zf.infolist():
        norm_rel = member.filename.replace("\\\\", "/")
        if not norm_rel or norm_rel.startswith("/"):
            continue
        target_path = os.path.abspath(os.path.join(base, norm_rel.replace("/", os.sep)))
        if os.path.normcase(os.path.commonpath([base, target_path])) != os.path.normcase(base):
            raise ValueError(f"Unsafe path in archive: {{member.filename!r}}")
        if member.is_dir() or norm_rel.endswith("/"):
            os.makedirs(target_path, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with zf.open(member) as src, open(target_path, "wb") as dst:
                dst.write(src.read())

def _bootstrap_and_run():
    working_dir = os.getcwd()
    repo_dir = os.path.join(working_dir, "_repo")
    os.makedirs(repo_dir, exist_ok=True)

    # 1. Unpack repository archive into _repo/
    zip_bytes = base64.b64decode(_REPO_ZIP_B64)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        _safe_unpack(z, repo_dir)

    # 2. Unpack and register external dependencies if dependencies.zip is present
    deps_dir = os.path.join(working_dir, "_deps")
    deps_zip = os.path.join(working_dir, "dependencies.zip")
    if os.path.isfile(deps_zip) and not os.path.isdir(deps_dir):
        try:
            with zipfile.ZipFile(deps_zip, "r") as dz:
                _safe_unpack(dz, deps_dir)
        except Exception as _e:
            print(f"Warning: Failed to extract dependencies.zip: {{_e}}", file=sys.stderr)

    if os.path.isdir(deps_dir):
        if deps_dir not in sys.path:
            sys.path.insert(0, deps_dir)
        try:
            import site
            site.addsitedir(deps_dir)
        except Exception:
            pass
        if hasattr(os, "add_dll_directory"):
            for root, dirs, _ in os.walk(deps_dir):
                for d in dirs:
                    if d.endswith(".libs"):
                        try:
                            os.add_dll_directory(os.path.join(root, d))
                        except Exception:
                            pass

    # 3. Locate entry point and configure sys.path / package context
    entry_rel = {entry_point_rel!r}
    entry_path = os.path.join(repo_dir, entry_rel.replace("/", os.sep))
    if not os.path.isfile(entry_path):
        raise FileNotFoundError(f"Entry point not found at: {{entry_path}}")

    pkg_parts = []
    cur_dir = os.path.dirname(os.path.abspath(entry_path))
    while os.path.isfile(os.path.join(cur_dir, "__init__.py")):
        pkg_parts.append(os.path.basename(cur_dir))
        parent = os.path.dirname(cur_dir)
        if parent == cur_dir:
            break
        cur_dir = parent
    pkg_parts.reverse()
    pkg_name = ".".join(pkg_parts) if pkg_parts else None
    import_root = cur_dir if pkg_name else os.path.dirname(entry_path)

    src_dir = os.path.join(repo_dir, "src")
    for p in (import_root, src_dir, repo_dir):
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)

    if pkg_name:
        importlib.import_module(pkg_name)
    else:
        entry_dir = os.path.dirname(entry_path)
        if entry_dir and entry_dir not in sys.path:
            sys.path.insert(0, entry_dir)

    # 4. Populate sys.argv and execute entry point in main_globals
    old_argv = sys.argv[:]
    sys.argv = [entry_path] + list(_CLI_ARGS)
    try:
        with open(entry_path, "r", encoding="utf-8") as f:
            source_code = f.read()

        main_globals = globals()
        main_globals["__file__"] = entry_path
        main_globals["__name__"] = "__main__"
        main_globals["__package__"] = pkg_name

        compiled_code = compile(source_code, entry_path, "exec")
        exec(compiled_code, main_globals)
    finally:
        sys.argv = old_argv

_bootstrap_and_run()
'''
    return bootstrapper.encode("utf-8")


def resolve_da_script(
    script_input,
    cli_args=None,
    github_token=None,
    force_cache=False,
    cache_root=None,
    forgejo_token=None,
    forgejo_hosts=None,
):
    """
    Resolve a script input for Design Automation into `(script_bytes, discovered_dependencies)`:
      1. GitHub or Forgejo/Gitea URL
      2. Local package / project directory
      3. Local `.py` script file
      4. Raw inline Python code string (evaluated as an expression when possible, else statements)
    """
    if not script_input or not isinstance(script_input, str):
        raise ValueError("script_input must be a non-empty string.")

    s = script_input.strip()
    is_single_line = "\n" not in s and "\r" not in s
    is_remote_repo = is_single_line and is_git_repo_url(s, extra_forgejo_hosts=forgejo_hosts)

    if is_single_line and (is_remote_repo or os.path.exists(s)):
        resolved = resolve_target(
            s,
            cli_args=cli_args,
            is_module=False,
            github_token=github_token,
            force_cache=force_cache,
            cache_root=cache_root,
            forgejo_token=forgejo_token,
            forgejo_hosts=forgejo_hosts,
        )
        # If it is a standalone single .py file with no package __init__.py and not a directory target:
        entry_dir = os.path.dirname(resolved.entry_file)
        pkg_init = os.path.join(entry_dir, "__init__.py")
        if (
            not is_remote_repo
            and os.path.isfile(s)
            and not os.path.isfile(pkg_init)
        ):
            with open(resolved.entry_file, "r", encoding="utf-8") as fh:
                source = fh.read()
            sibling_files = _find_local_sibling_modules(source, entry_dir, resolved.entry_file)
            if not cli_args and not sibling_files:
                return source.encode("utf-8"), resolved.dependencies

            bundled = [resolved.entry_file]
            queue_files = list(sibling_files)
            seen = {os.path.normcase(resolved.entry_file)}
            while queue_files:
                sib = queue_files.pop(0)
                norm_sib = os.path.normcase(sib)
                if norm_sib in seen:
                    continue
                seen.add(norm_sib)
                bundled.append(sib)
                with open(sib, "r", encoding="utf-8", errors="replace") as sfh:
                    sib_src = sfh.read()
                for nested in _find_local_sibling_modules(sib_src, entry_dir, sib):
                    if os.path.normcase(nested) not in seen:
                        queue_files.append(nested)

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for fpath in bundled:
                    zf.write(fpath, arcname=os.path.basename(fpath))
            return (
                build_repo_bootstrapper(
                    buf.getvalue(),
                    os.path.basename(resolved.entry_file),
                    cli_args=cli_args,
                ),
                resolved.dependencies,
            )

        # Otherwise package the directory preserving package folder names when `__init__.py` exists
        pack_root = resolved.project_root or os.path.dirname(resolved.entry_file)
        pkg_parent = find_package_root_parent(resolved.entry_file)
        if os.path.isfile(os.path.join(pack_root, "__init__.py")) and pkg_parent != pack_root:
            pkg_folder_name = os.path.basename(pack_root)
            zip_bytes = zip_project_directory(pack_root, arc_prefix=pkg_folder_name)
            rel_inside_pkg = os.path.relpath(resolved.entry_file, pack_root).replace("\\", "/")
            entry_rel = f"{pkg_folder_name}/{rel_inside_pkg}"
        else:
            zip_bytes = zip_project_directory(pack_root)
            entry_rel = os.path.relpath(resolved.entry_file, pack_root).replace("\\", "/")

        return (
            build_repo_bootstrapper(zip_bytes, entry_rel, cli_args=cli_args),
            resolved.dependencies,
        )

    # A single-line input ending in .py that does not exist is always a missing-file error
    if is_single_line and s.lower().endswith(".py"):
        raise FileNotFoundError(f"Script file or directory not found: {s}")

    # Inline Python code string: check expression vs statements, and reject non-Python path inputs containing slashes
    code_str = script_input
    is_expr = False
    is_valid_python = False
    try:
        compile(code_str, "<inline>", "eval")
        is_expr = True
        is_valid_python = True
    except SyntaxError:
        try:
            compile(code_str, "<inline>", "exec")
            is_valid_python = True
        except SyntaxError:
            is_valid_python = False

    if not is_valid_python and is_single_line and (os.sep in s or "/" in s):
        raise FileNotFoundError(f"Script file or directory not found: {s}")

    if is_expr:
        code_str = f"result = eval(compile({code_str!r}, '<inline>', 'eval'), globals())\n"

    if cli_args:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("inline_script.py", code_str)
        return build_repo_bootstrapper(buf.getvalue(), "inline_script.py", cli_args=cli_args), []
    return code_str.encode("utf-8"), []


# ---------------------------------------------------------------------------
# ABI-Targeted Wheelhouse Builder & Persistent Caching
# ---------------------------------------------------------------------------


def compute_bytes_sha256(data):
    """Compute the SHA-256 hex digest of raw `bytes`."""
    return hashlib.sha256(data).hexdigest()


def get_local_runtime_info():
    """Return `(py_ver, platform_tag)` for the current Python interpreter (e.g. `('3.11', 'win_amd64')`)."""
    py_ver = f"{sys.version_info[0]}.{sys.version_info[1]}"
    plat = sysconfig.get_platform().replace("-", "_").replace(".", "_")
    return py_ver, plat


def compute_deps_hash(
    dependencies,
    server_py_ver="3.11",
    server_platform="win_amd64",
    lockfile_path=None,
):
    """Compute a deterministic SHA-256 hash over dependencies, optional `requirements.lock`, and target runtime ABI."""
    norm = sorted(normalize_dependency_list(dependencies))
    payload = {
        "dependencies": norm,
        "python_version": server_py_ver,
        "platform": server_platform,
    }
    if lockfile_path and os.path.isfile(lockfile_path):
        payload["lockfile_sha256"] = compute_file_sha256(lockfile_path)
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _pip_module_available():
    """Return True if `sys.executable -m pip` is available in the current interpreter."""
    try:
        return importlib.util.find_spec("pip") is not None
    except Exception:
        return False


def _platform_to_uv_platform(platform_tag):
    """Map pip `--platform` tag (e.g. `win_amd64`) to `uv pip install --python-platform` value."""
    tag = (platform_tag or "").lower()
    if "win" in tag and ("amd64" in tag or "x86_64" in tag):
        return "x86_64-pc-windows-msvc"
    if "win" in tag and "arm64" in tag:
        return "aarch64-pc-windows-msvc"
    if "linux" in tag and "aarch64" in tag:
        return "aarch64-unknown-linux-gnu"
    if "linux" in tag:
        return "x86_64-unknown-linux-gnu"
    if "macosx" in tag and "arm64" in tag:
        return "aarch64-apple-darwin"
    if "macosx" in tag:
        return "x86_64-apple-darwin"
    return platform_tag


def build_pip_install_cmd(
    dependencies,
    target_dir,
    server_py_ver,
    server_platform,
    use_uv=None,
    lockfile_path=None,
    index_url=None,
    find_links=None,
    no_index=None,
):
    """
    Build the subprocess command to install `dependencies` (or hash-locked `lockfile_path`)
    into `target_dir` targeting `(server_py_ver, server_platform)`. Automatically prefers
    `uv pip install` for cross-version installs when `uv` is available, or when `pip` is absent.
    """
    local_py_ver, local_platform = get_local_runtime_info()
    cross_target = (server_py_ver != local_py_ver) or (server_platform != local_platform)

    if use_uv is None:
        has_uv = shutil.which("uv") is not None
        use_uv = has_uv if cross_target else (not _pip_module_available() and has_uv)

    eff_index_url = index_url if index_url is not None else os.environ.get("REVIT_WIRE_INDEX_URL")
    eff_find_links = find_links if find_links is not None else os.environ.get("REVIT_WIRE_FIND_LINKS")
    eff_no_index = (
        bool(no_index)
        if no_index is not None
        else os.environ.get("REVIT_WIRE_NO_INDEX", "").strip().lower() in ("1", "true", "yes")
    )

    if use_uv:
        cmd = [
            shutil.which("uv") or "uv",
            "pip",
            "install",
            "--quiet",
            "--target",
            target_dir,
            "--python-version",
            server_py_ver,
            "--python-platform",
            _platform_to_uv_platform(server_platform),
            "--only-binary",
            ":all:",
        ]
    else:
        pip_exe = (
            [sys.executable, "-m", "pip"]
            if _pip_module_available()
            else [shutil.which("pip") or "pip"]
        )
        cmd = pip_exe + [
            "install",
            "--quiet",
            "--disable-pip-version-check",
            "--no-input",
            "--target",
            target_dir,
            "--upgrade",
        ]
        if cross_target:
            cmd.extend(
                [
                    "--python-version",
                    server_py_ver,
                    "--platform",
                    server_platform,
                    "--implementation",
                    "cp",
                    "--only-binary=:all:",
                ]
            )

    if eff_no_index:
        cmd.append("--no-index")
    elif eff_index_url:
        cmd.extend(["--index-url", str(eff_index_url).strip()])

    if eff_find_links:
        links = [eff_find_links] if isinstance(eff_find_links, str) else list(eff_find_links)
        for link in links:
            if link:
                cmd.extend(["--find-links", str(link).strip()])

    if lockfile_path and os.path.isfile(lockfile_path):
        cmd.extend(["--require-hashes", "-r", os.path.abspath(lockfile_path)])
    else:
        cmd.extend(dependencies)
    return cmd


def _canonicalize_pkg_name(spec):
    base = re.split(r"[<>=!~;\[\s@]", str(spec), maxsplit=1)[0].strip()
    return re.sub(r"[-_.]+", "-", base).lower()


def _extract_unavailable_packages(error_output, candidate_deps):
    """Identify candidate package specs explicitly reported as unavailable/wheel-less by pip or uv."""
    if not error_output or not candidate_deps:
        return []
    by_canon = {_canonicalize_pkg_name(dep): dep for dep in candidate_deps}
    patterns = (
        r"No matching distribution found for\s+([A-Za-z0-9._-]+)",
        r"satisfies the requirement\s+([A-Za-z0-9._-]+)",
        r"no wheels for\s+([A-Za-z0-9._-]+)",
        r"versions of\s+([A-Za-z0-9._-]+)\s+have no wheels",
        r"([A-Za-z0-9._-]+)\s+was not found in the package registry",
        r"([A-Za-z0-9._-]+)(?:==[^\s,]+)?\s+has no wheels",
    )
    found = []
    for pat in patterns:
        for match in re.finditer(pat, error_output, flags=re.IGNORECASE):
            canon = _canonicalize_pkg_name(match.group(1))
            orig = by_canon.get(canon)
            if orig and orig not in found:
                found.append(orig)
    return found


def run_wheelhouse_install(
    dependencies,
    target_dir,
    server_py_ver="3.11",
    server_platform="win_amd64",
    skip_unavailable=False,
    lockfile_path=None,
    index_url=None,
    find_links=None,
    no_index=None,
):
    """Run `pip install --target` (or `uv pip install --target`) into `target_dir`."""
    has_lock = bool(lockfile_path and os.path.isfile(lockfile_path))
    remaining = normalize_dependency_list(dependencies)
    if not remaining and not has_lock:
        return
    os.makedirs(target_dir, exist_ok=True)

    run_kwargs = {"capture_output": True, "text": True}
    if any(k in os.environ for k in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP")):
        clean_env = os.environ.copy()
        for k in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP"):
            clean_env.pop(k, None)
        run_kwargs["env"] = clean_env

    while True:
        cmd = build_pip_install_cmd(
            remaining,
            target_dir,
            server_py_ver,
            server_platform,
            lockfile_path=lockfile_path if has_lock else None,
            index_url=index_url,
            find_links=find_links,
            no_index=no_index,
        )
        proc = subprocess.run(cmd, **run_kwargs)
        if proc.returncode == 0:
            return
        detail = (proc.stderr or proc.stdout or "").strip()
        if skip_unavailable and not has_lock:
            bad_specs = _extract_unavailable_packages(detail, remaining)
            if bad_specs:
                for bad in bad_specs:
                    print(
                        f"WARNING: Skipping package '{bad}' (no prebuilt wheel available for "
                        f"Python {server_py_ver} on {server_platform}).",
                        file=sys.stderr,
                    )
                remaining = [d for d in remaining if d not in bad_specs]
                if not remaining:
                    return
                continue
        target_desc = lockfile_path if has_lock else remaining
        raise RuntimeError(
            f"Failed to stage dependencies {target_desc} for Python {server_py_ver} ({server_platform}):\n{detail}"
        )


def stage_dependencies_dir(
    project_root,
    dependencies,
    server_py_ver,
    server_platform,
    force=False,
    lockfile_path=None,
    index_url=None,
    find_links=None,
    no_index=None,
):
    """
    Stage `dependencies` (or `requirements.lock`) into `<project_root>/.revit-rpc/site-packages`,
    skipping `pip` when `<project_root>/.revit-rpc/lock.json` matches the computed `dep_hash`.
    """
    eff_lock = lockfile_path or discover_project_lockfile(project_root)
    norm_deps = normalize_dependency_list(dependencies)
    if not norm_deps and not eff_lock:
        return None

    cache_dir = os.path.join(project_root, ".revit-rpc")
    site_packages_dir = os.path.join(cache_dir, "site-packages")
    lock_file = os.path.join(cache_dir, "lock.json")

    expected_hash = compute_deps_hash(
        norm_deps, server_py_ver, server_platform, lockfile_path=eff_lock
    )

    if not force and os.path.isdir(site_packages_dir) and os.path.isfile(lock_file):
        try:
            with open(lock_file, "r", encoding="utf-8") as fh:
                lock_data = json.load(fh)
            if lock_data.get("hash") == expected_hash:
                return site_packages_dir
        except (OSError, ValueError):
            pass

    os.makedirs(site_packages_dir, exist_ok=True)
    extra_install_kw = {}
    if eff_lock:
        extra_install_kw["lockfile_path"] = eff_lock
    if index_url is not None:
        extra_install_kw["index_url"] = index_url
    if find_links is not None:
        extra_install_kw["find_links"] = find_links
    if no_index is not None:
        extra_install_kw["no_index"] = no_index

    run_wheelhouse_install(
        norm_deps,
        site_packages_dir,
        server_py_ver,
        server_platform,
        **extra_install_kw,
    )

    lock_payload = {
        "hash": expected_hash,
        "dependencies": norm_deps,
        "python_version": server_py_ver,
        "platform": server_platform,
    }
    if eff_lock:
        lock_payload["lockfile_sha256"] = compute_file_sha256(eff_lock)
    try:
        with open(lock_file, "w", encoding="utf-8") as fh:
            json.dump(lock_payload, fh, indent=2)
    except OSError:
        pass

    return site_packages_dir


def ensure_cached_wheelhouse_zip(
    dependencies,
    server_py_ver="3.11",
    server_platform="win_amd64",
    force=False,
    cache_root=None,
    skip_unavailable=False,
    lockfile_path=None,
    index_url=None,
    find_links=None,
    no_index=None,
):
    """
    Build (or load from `<cache_root>/deps/dependencies-<dep_hash>.zip`) a zipped
    wheelhouse targeting `(server_py_ver, server_platform)`.
    Returns `(dep_hash, zip_bytes, zip_path)`.
    """
    has_lock = bool(lockfile_path and os.path.isfile(lockfile_path))
    norm_deps = normalize_dependency_list(dependencies)
    if not norm_deps and not has_lock:
        return None, None, None

    dep_hash = compute_deps_hash(
        norm_deps,
        server_py_ver,
        server_platform,
        lockfile_path=lockfile_path if has_lock else None,
    )
    deps_cache_dir = os.path.join(get_cache_root(cache_root), "deps")
    os.makedirs(deps_cache_dir, exist_ok=True)
    zip_path = os.path.join(deps_cache_dir, f"dependencies-{dep_hash}.zip")

    if not force and os.path.isfile(zip_path) and os.path.getsize(zip_path) > 0:
        with open(zip_path, "rb") as fh:
            return dep_hash, fh.read(), zip_path

    tmp_dir = tempfile.mkdtemp(prefix="revit_wire_deps_")
    try:
        wheelhouse_dir = os.path.join(tmp_dir, "wheelhouse")
        os.makedirs(wheelhouse_dir, exist_ok=True)
        extra_install_kw = {}
        if skip_unavailable:
            extra_install_kw["skip_unavailable"] = True
        if has_lock:
            extra_install_kw["lockfile_path"] = lockfile_path
        if index_url is not None:
            extra_install_kw["index_url"] = index_url
        if find_links is not None:
            extra_install_kw["find_links"] = find_links
        if no_index is not None:
            extra_install_kw["no_index"] = no_index

        run_wheelhouse_install(
            norm_deps,
            wheelhouse_dir,
            server_py_ver,
            server_platform,
            **extra_install_kw,
        )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(wheelhouse_dir):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for fname in sorted(files):
                    if fname.endswith((".pyc", ".pyo")):
                        continue
                    full_path = os.path.join(root, fname)
                    rel_path = os.path.relpath(full_path, wheelhouse_dir).replace("\\", "/")
                    zf.write(full_path, arcname=rel_path)

        zip_bytes = buf.getvalue()
        try:
            with open(zip_path, "wb") as fh:
                fh.write(zip_bytes)
        except OSError:
            pass
        return dep_hash, zip_bytes, zip_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def ensure_cached_wheelhouse_bundle(
    dependencies,
    server_py_ver="3.11",
    server_platform="win_amd64",
    force=False,
    cache_root=None,
    skip_unavailable=False,
    lockfile_path=None,
    index_url=None,
    find_links=None,
    no_index=None,
):
    """
    Build or load a cached wheelhouse zip and return `(dep_hash, zip_bytes, zip_path, deps_zip_sha256)`.
    Returns `(None, None, None, None)` when there are no dependencies or lockfile.
    """
    dep_hash, zip_bytes, zip_path = ensure_cached_wheelhouse_zip(
        dependencies,
        server_py_ver=server_py_ver,
        server_platform=server_platform,
        force=force,
        cache_root=cache_root,
        skip_unavailable=skip_unavailable,
        lockfile_path=lockfile_path,
        index_url=index_url,
        find_links=find_links,
        no_index=no_index,
    )
    if zip_bytes is None:
        return None, None, None, None
    return dep_hash, zip_bytes, zip_path, compute_bytes_sha256(zip_bytes)


def find_client_distribution_spec(module_name):
    """Find the package requirement spec (`name==version`) providing top-level `module_name`."""
    top_pkg = module_name.split(".", 1)[0]
    try:
        pkg_to_dists = importlib.metadata.packages_distributions()
        dists = pkg_to_dists.get(top_pkg) or []
        if dists:
            dist_name = dists[0]
            version = importlib.metadata.version(dist_name)
            return f"{dist_name}=={version}"
    except Exception:
        pass

    try:
        version = importlib.metadata.version(top_pkg)
        return f"{top_pkg}=={version}"
    except Exception:
        return top_pkg


def is_virtual_environment():
    """Return True when the current Python interpreter is running inside a virtual environment."""
    return (getattr(sys, "base_prefix", sys.prefix) != sys.prefix) or hasattr(sys, "real_prefix")


def discover_venv_pypi_packages(site_dirs=None):
    """
    Return sorted unpinned PyPI package names installed in the active virtual environment,
    excluding packaging tools (`pip`, `setuptools`, `wheel`), internal `revire` packages,
    and local/editable `file://` distributions (via PEP 610 `direct_url.json`).
    Returns `[]` when not running inside a virtual environment unless `site_dirs` is explicitly provided.
    """
    if site_dirs is None:
        if not is_virtual_environment():
            return []
        venv_root = os.path.normcase(os.path.abspath(sys.prefix))
        search_dirs = [
            p
            for p in get_client_site_packages()
            if os.path.normcase(os.path.abspath(p)).startswith(venv_root)
        ]
    else:
        search_dirs = [os.path.abspath(p) for p in site_dirs if p and os.path.isdir(p)]

    if not search_dirs:
        return []

    by_canon = {}
    for dist in importlib.metadata.distributions(path=search_dirs):
        try:
            raw_name = (dist.metadata.get("Name") or getattr(dist, "name", "") or "").strip()
        except Exception:
            raw_name = ""
        if not raw_name:
            continue

        canon = _canonicalize_pkg_name(raw_name)
        if not canon or canon in _INTERNAL_PACKAGES or canon in _PACKAGING_TOOLS:
            continue

        try:
            direct_url_raw = dist.read_text("direct_url.json")
        except Exception:
            direct_url_raw = None

        if direct_url_raw:
            try:
                direct_info = json.loads(direct_url_raw)
                url = str(direct_info.get("url") or "")
                if url.lower().startswith("file:") or "dir_info" in direct_info:
                    continue
            except Exception:
                pass

        if canon not in by_canon:
            by_canon[canon] = raw_name

    return [by_canon[k] for k in sorted(by_canon)]


def get_client_site_packages():
    """Return existing `site-packages` directories from the active client Python environment."""
    candidates = []
    try:
        for p in site.getsitepackages():
            if os.path.isdir(p) and "site-packages" in p.lower() and p not in candidates:
                candidates.append(p)
    except AttributeError:
        pass

    try:
        user_site = site.getusersitepackages()
        if isinstance(user_site, str) and os.path.isdir(user_site) and user_site not in candidates:
            candidates.append(user_site)
    except AttributeError:
        pass

    for p in sys.path:
        if p and os.path.isdir(p) and "site-packages" in p.lower() and p not in candidates:
            candidates.append(p)

    return candidates

