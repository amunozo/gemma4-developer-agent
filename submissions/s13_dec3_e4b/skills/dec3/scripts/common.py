"""Shared helpers for the ``dec3`` skill scripts (locate, pick, show, check, finish).

Ported from ``arms/DEC2t_e4b/skills/dec2/scripts/common.py`` (itself partly ported from the
MIT-licensed artifact of "Who Should Own the Loop?", see ``LICENSE-MIT.txt``), with the DEC3
changes C1-C7 of ``notes/dec3_2026-11-04/design.md``:

* C1 ``parse_args`` keeps bare tokens (``opts["_pos"]``) and ``one_value`` accepts any shape ADK
  can deliver (right key, wrong key, list repr, ``--`` positional args).
* C2 ``split_items`` understands list/tuple reprs, backticks, quotes and space-separated paths.
* C3 ``baseline_text`` only reads tracked paths.
* C4 ``resolve_path`` maps what a model writes to one tracked path (or suggests three).
* C5 one JSON state file ``<repo>/.git/dec3/state.json``.
* C6 ``tracked_py`` indexes only baseline-tracked sources (never the ADK wrapper file).
* C7 ``remaining_seconds`` from the mtime of the ``_swegemma_baseline`` tag.

Stdlib only; runs in the task sandbox (Python >= 3.10). Scripts run with ``runpy.run_path`` from
a temporary directory that is NOT the repository, so the repository is found through ``PWD``.
Nothing here raises on bad input: callers print one ``ERROR:`` line instead.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import time

BASELINE_TAG = "_swegemma_baseline"
STATE_DIRNAME = "dec3"
STATE_FILE = "state.json"
GIT_TIMEOUT = 30
TIME_CAP = 300  # s: eval_config max_time_minutes 5
MAX_ROUNDS = 3  # = repair_loop max_iterations

TEST_DIRS = {"tests", "test", "testing"}
NON_SOURCE_DIRS = {"docs", "docs_src", "examples", "benchmarks"}
SKIP_DIRS = {
    ".git", ".hg", ".svn", "build", "dist", "venv", ".venv", "site-packages", "node_modules",
    "__pycache__", ".tox", ".nox", ".eggs", ".mypy_cache", ".pytest_cache",
}

# literal calls printed after an error, so the model can retry with the right shape
CALL_LOCATE = ('the tool run_skill_script with skill_name "dec3", file_path "scripts/locate.py" '
               'and args {"query": "<the issue title and the names it mentions>"}')
CALL_PICK = ('the tool run_skill_script with skill_name "dec3", file_path "scripts/pick.py" '
             'and args {"files": "<path/one.py>,<path/two.py>"}')
CALL_SHOW = 'the tool run_skill_script with skill_name "dec3" and file_path "scripts/show.py", no args'
CALL_CHECK = 'the tool run_skill_script with skill_name "dec3" and file_path "scripts/check.py", no args'


# --------------------------------------------------------------------------- repo discovery


def find_repo_root() -> str | None:
    """The task repository: ``PWD`` first (the ADK wrapper chdirs to a temp dir), then the cwd,
    then ``/workspace``, then upwards from ``PWD``. ``.git`` may be a file (worktree)."""
    for cand in (os.environ.get("PWD"), os.getcwd(), "/workspace"):
        if cand and os.path.exists(os.path.join(cand, ".git")):
            return os.path.abspath(cand)
    path = os.path.abspath(os.environ.get("PWD") or os.getcwd())
    while True:
        if os.path.exists(os.path.join(path, ".git")):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def git(root: str, *args: str, timeout: int = GIT_TIMEOUT):
    try:
        proc = subprocess.run(
            ["git", "-C", root, *args],
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", f"git failed: {type(exc).__name__}: {exc}"


def git_bytes(root: str, *args: str, timeout: int = 60):
    """git with raw bytes on stdout (a diff must round-trip exactly)."""
    try:
        proc = subprocess.run(["git", "-C", root, *args], capture_output=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, b"", f"git failed: {type(exc).__name__}: {exc}"


def git_out(root: str, *args: str, timeout: int = GIT_TIMEOUT) -> str | None:
    rc, out, _ = git(root, *args, timeout=timeout)
    return out if rc == 0 else None


def baseline_ref(root: str) -> str:
    """The task's baseline ref: the ``_swegemma_baseline`` tag, else ``HEAD``."""
    rc, _, _ = git(root, "rev-parse", "--verify", "-q", BASELINE_TAG + "^{commit}")
    return BASELINE_TAG if rc == 0 else "HEAD"


_TRACKED_CACHE: dict[str, list[str]] = {}


def tracked_files(root: str) -> list[str]:
    """Every path in the index (baseline-tracked; untracked files such as the ADK wrapper
    ``.adk_exec_<hex>.py`` never appear)."""
    if root in _TRACKED_CACHE:
        return _TRACKED_CACHE[root]
    rc, out, _ = git(root, "ls-files", "-z")
    files = [p for p in out.split("\0") if p.strip()] if rc == 0 else []
    _TRACKED_CACHE[root] = files
    return files


def baseline_bytes(root: str, path: str) -> bytes | None:
    """Raw contents of a tracked ``path`` at the baseline commit, else ``None``."""
    if not path or path not in set(tracked_files(root)):
        return None
    rc, out, _ = git_bytes(root, "show", f"{baseline_ref(root)}:{path}")
    return out if rc == 0 else None


def baseline_text(root: str, path: str) -> str | None:
    """Contents of ``path`` at the baseline commit, or ``None`` (C3: only tracked paths, so a
    garbled name such as ``['rich/prompt.py']`` is never shown as an empty file)."""
    data = baseline_bytes(root, path)
    return None if data is None else data.decode("utf-8", "replace")


# ------------------------------------------------------------------------- path predicates


def _parts(rel: str) -> list[str]:
    return [p for p in (rel or "").replace("\\", "/").split("/") if p and p != "."]


def is_test_rel(rel: str) -> bool:
    parts = _parts(rel)
    if not parts:
        return False
    if any(p in TEST_DIRS for p in parts[:-1]):
        return True
    base = parts[-1]
    if base == "conftest.py":
        return True
    return base.endswith(".py") and (base.startswith("test_") or base.endswith("_test.py"))


def is_non_source_rel(rel: str) -> bool:
    return any(p in NON_SOURCE_DIRS or p in SKIP_DIRS for p in _parts(rel)[:-1])


def is_hidden_rel(rel: str) -> bool:
    return any(p.startswith(".") for p in _parts(rel))


def is_harness_rel(rel: str) -> bool:
    """Files the harness writes into the baseline (stubs, runner config) or the ADK wrapper."""
    parts = _parts(rel)
    base = parts[-1] if parts else ""
    return base.startswith(("_swegemma", ".adk_exec_")) or base in ("sitecustomize.py", "usercustomize.py")


def tracked_py(root: str) -> list[str]:
    """C6: baseline-tracked ``.py`` files (``git ls-files -- '*.py'``), minus dot-paths and the
    harness's own files. The ADK wrapper embeds every skill script as string literals and sits
    untracked in the repo root, so an ``os.walk`` index would rank it."""
    out = []
    for rel in tracked_files(root):
        if not rel.endswith(".py") or is_hidden_rel(rel) or is_harness_rel(rel):
            continue
        out.append(rel)
    return out


# ------------------------------------------------------------------------------ path resolve


_PREFIXES = ("/workspace/", "workspace/")


def clean_path(item) -> str:
    """Strip what models wrap paths in: quotes, backticks, brackets, ``./``, ``/workspace/``,
    diff prefixes, ``:line`` suffixes and ``(N lines)`` notes."""
    s = str(item or "").strip()
    s = re.sub(r"^\s*(?:files?|paths?|filepath)\s*[:=]\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"(?<=\S)\s*\([^()]*\)\s*$", "", s)  # "a.py (3 py)", "a.py (376 lines)"
    prev = None
    while s != prev:
        prev = s
        s = s.strip().strip("[]()`'\",;{} \t")
    s = s.replace("\\", "/")
    s = re.sub(r"(\.py)(?::\d+.*|::.*)$", r"\1", s)  # rich/prompt.py:75, a.py::Foo.bar
    for pre in _PREFIXES:
        if s.startswith(pre) and len(s) > len(pre):
            s = s[len(pre):]
    while s.startswith("./"):
        s = s[2:]
    s = s.lstrip("/")
    return s.rstrip("/").strip()


def _looks_like_path(tok: str) -> bool:
    t = clean_path(tok)
    return bool(t) and ("/" in t or t.endswith(".py"))


def _unique(matches: list[str]) -> str | None:
    if len(matches) == 1:
        return matches[0]
    src = [m for m in matches if not is_test_rel(m) and not is_non_source_rel(m)]
    if len(src) == 1:
        return src[0]
    return None


def resolve_path(root: str, item) -> tuple[str | None, list[str]]:
    """C4: one tracked path for what the model wrote, else ``(None, three closest paths)``.

    Order: exact tracked path; dotted module (``rich.prompt`` -> ``rich/prompt.py`` or
    ``.../__init__.py``, trailing ``.Class.method`` parts dropped); unique tracked suffix on a
    path boundary (``dependencies/models.py``); unique basename (only for a bare file name).
    Ties are broken towards a single non-test, non-docs file."""
    try:
        s = clean_path(item)
        tracked = tracked_files(root)
        tset = set(tracked)
        if not s:
            return None, []
        if s in tset:
            return s, []
        if s[:2] in ("a/", "b/") and s[2:] in tset:  # diff prefixes
            return s[2:], []
        # dotted module, e.g. rich.prompt or fastapi.dependencies.utils.solve_dependencies
        if "/" not in s and not s.endswith(".py") and re.fullmatch(r"[A-Za-z_][\w.]*", s) and "." in s:
            parts = [p for p in s.split(".") if p]
            for k in range(len(parts), 0, -1):
                stem = "/".join(parts[:k])
                for cand in (f"{stem}.py", f"{stem}/__init__.py", f"src/{stem}.py",
                             f"src/{stem}/__init__.py"):
                    if cand in tset:
                        return cand, []
        if "/" in s:
            hits = [t for t in tracked if t.endswith("/" + s)]
            got = _unique(hits)
            if got:
                return got, []
        else:
            hits = [t for t in tracked if t.rsplit("/", 1)[-1] == s]
            got = _unique(hits)
            if got:
                return got, []
            if not s.endswith(".py"):
                hits = [t for t in tracked if t.rsplit("/", 1)[-1] == s + ".py"]
                got = _unique(hits)
                if got:
                    return got, []
        pool = [t for t in tracked if not is_hidden_rel(t)]
        close = difflib.get_close_matches(s, pool, n=3, cutoff=0.0)
        base = s.rsplit("/", 1)[-1]
        same_base = [t for t in pool if t.rsplit("/", 1)[-1] == base]
        sugg = []
        for t in same_base + close:
            if t not in sugg:
                sugg.append(t)
        return None, sugg[:3]
    except Exception:  # noqa: BLE001 - never raise
        return None, []


# -------------------------------------------------------------------------------- state


def git_dir(root: str) -> str:
    direct = os.path.join(root, ".git")
    if os.path.isdir(direct):
        return direct
    out = git_out(root, "rev-parse", "--absolute-git-dir")
    return out.strip() if out and out.strip() else direct


def state_dir(root: str, create: bool = True) -> str:
    path = os.path.join(git_dir(root), STATE_DIRNAME)
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def state_path(root: str) -> str:
    return os.path.join(state_dir(root, create=False), STATE_FILE)


def load_state(root: str) -> dict:
    """C5: the whole pipeline state, ``{}`` when missing or unreadable."""
    try:
        with open(state_path(root), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(root: str, state: dict) -> None:
    path = os.path.join(state_dir(root), STATE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def read_text_file(path: str) -> str | None:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    return data.decode("utf-8", "replace")


def is_text_bytes(data: bytes) -> bool:
    return b"\0" not in data[:8192]


# --------------------------------------------------------------------------------- arguments

_EMPTY_VALUES = {"", "none", "null", "nil", "undefined"}


def parse_args(argv) -> dict:
    """C1: ``["--key", "value", "--k=v", "bare", "--", "pos"]`` -> ``{"key": "value", "k": "v",
    "_pos": [...]}``.

    A bare ``--`` makes every later token positional (ADK puts ``positional_args`` after it).
    Bare tokens directly after a key's value are appended to that value with one space, so a list
    ``["--files", "a.py", "b.py"]`` keeps both paths. Other bare tokens go to ``_pos``."""
    opts: dict = {"_pos": []}
    try:
        argv = [str(a) for a in (argv or [])][1:]
    except Exception:  # noqa: BLE001
        return opts
    i = 0
    last_key = None
    positional_only = False
    while i < len(argv):
        arg = argv[i]
        if positional_only:
            opts["_pos"].append(arg)
            i += 1
            continue
        if arg == "--":
            positional_only = True
            last_key = None
            i += 1
            continue
        if arg.startswith("--") and len(arg) > 2:
            name = arg[2:]
            value = None
            if "=" in name:
                name, value = name.split("=", 1)
            elif i + 1 < len(argv):
                value = argv[i + 1]
                i += 1
            else:
                value = ""
            key = name.strip().lower()
            if key == "_pos":
                key = "pos_"
            opts[key] = value
            last_key = key
            i += 1
            continue
        if last_key is not None:
            prev = opts.get(last_key) or ""
            opts[last_key] = (prev + " " + arg) if prev else arg
        else:
            opts["_pos"].append(arg)
        i += 1
    return opts


def _nonempty(value) -> bool:
    return value is not None and str(value).strip().lower() not in _EMPTY_VALUES


def one_value(opts: dict, key: str) -> str | None:
    """C1: the script's single value, whatever shape it arrived in.

    ``opts[key]``; else the first non-empty value under any other key; else the joined bare
    tokens (single-dash flags dropped); else ``None``."""
    try:
        key = (key or "").lower()
        if _nonempty(opts.get(key)):
            return str(opts[key]).strip()
        for k, v in opts.items():
            if k in ("_pos", key):
                continue
            if _nonempty(v):
                return str(v).strip()
        pos = [str(p) for p in (opts.get("_pos") or []) if str(p).strip()]
        pos = [p for p in pos if not re.fullmatch(r"-[A-Za-z]", p.strip())]
        joined = " ".join(p.strip() for p in pos)
        return joined if _nonempty(joined) else None
    except Exception:  # noqa: BLE001
        return None


def _literal_list(s: str):
    try:
        val = ast.literal_eval(s)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(val, (list, tuple, set)):
        out = []
        for v in val:
            if isinstance(v, (list, tuple)):
                out.extend(str(x) for x in v)
            elif v is not None:
                out.append(str(v))
        return out
    if isinstance(val, str):
        return [val]
    return None


def split_items(value) -> list[str]:
    """C2: a comma/newline/semicolon separated list of paths -> cleaned items.

    ``"['a.py', 'b.py']"`` and ``"('a.py',)"`` are read as Python literals; ``"a.py b.py"`` is
    split on spaces when the tokens look like paths; quotes, backticks, brackets and ``(3 py)``
    style notes are stripped from every item."""
    try:
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            raw = [str(v) for v in value]
        else:
            s = str(value).strip()
            s = re.sub(r"^\s*(?:files?|paths?)\s*[:=]\s*", "", s, flags=re.IGNORECASE)
            if not s:
                return []
            raw = None
            if s[0] in "[(":
                raw = _literal_list(s)
            if raw is None:
                raw = [s]
        items: list[str] = []
        for chunk_src in raw:
            for chunk in re.split(r"[,\n;]+", chunk_src):
                chunk = re.sub(r"\s*\(\s*\d[^()]*\)\s*$", "", chunk.strip())
                toks = chunk.split()
                if len(toks) > 1 and any(_looks_like_path(t) for t in toks):
                    cands = [clean_path(t) for t in toks if _looks_like_path(t)]
                else:
                    cands = [clean_path(chunk)]
                for c in cands:
                    if c and c not in items:
                        items.append(c)
        return items
    except Exception:  # noqa: BLE001
        return []


# ---------------------------------------------------------------------------------- output


def report(text: str, cap: int) -> None:
    """Print ``text`` on stdout, hard-capped (never raises)."""
    text = (text or "").rstrip("\n")
    if len(text) > cap:
        note = f"\n... (output truncated at {cap} chars)"
        text = text[: max(0, cap - len(note))] + note
    try:
        sys.stdout.write(text + "\n")
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "ascii"
        sys.stdout.write(text.encode(enc, "replace").decode(enc, "replace") + "\n")
    sys.stdout.flush()


def fence_for(text: str) -> str:
    """A backtick fence that the file's own content cannot close."""
    longest = run = 0
    for ch in text or "":
        if ch == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return "`" * max(3, longest + 1)


def fmt_int(n: int) -> str:
    return f"{int(n):,}"


# ------------------------------------------------------------------------------ diff / time


def changed_paths(root: str) -> list[str]:
    """Repo paths in the harness diff (``git add -N . && git diff <baseline>``), without
    ``__pycache__``/``.pyc``, dot-paths or the ADK wrapper. Leaves the index as it was found:
    the intent-to-add entries are dropped again with ``git reset -q``."""
    ref = baseline_ref(root)
    git(root, "add", "-N", ".")
    rc, out, _ = git_bytes(root, "diff", "--name-only", "-z", "--no-renames", ref)
    if rc != 0:
        rc, out, _ = git_bytes(root, "diff", "--name-only", "-z", "--no-renames", "HEAD")
    git(root, "reset", "-q")
    paths = []
    for p in out.decode("utf-8", "replace").split("\0"):
        p = p.strip()
        if not p or "__pycache__" in p.split("/") or p.endswith((".pyc", ".pyo")):
            continue
        if is_hidden_rel(p) or is_harness_rel(p):
            continue
        paths.append(p)
    return sorted(set(paths))


def diff_bytes(root: str, paths: list[str]) -> bytes:
    """The binary diff of ``paths`` against the baseline (what the harness would submit)."""
    if not paths:
        return b""
    ref = baseline_ref(root)
    git(root, "add", "-N", ".")
    rc, out, _ = git_bytes(root, "diff", "--binary", "--no-renames", ref, "--", *paths)
    git(root, "reset", "-q")
    return out if rc == 0 else b""


def diff_sha(root: str, paths: list[str] | None = None) -> str:
    if paths is None:
        paths = changed_paths(root)
    return hashlib.sha1(diff_bytes(root, paths)).hexdigest()


def remaining_seconds(root: str) -> float | None:
    """C7: seconds left of the 5-minute session, from the mtime of the baseline tag (the harness
    tags the baseline just before the agent starts). Port of MA3 ``check.py:mtime_remaining``."""
    try:
        gd = git_dir(root)
        for rel in (os.path.join("refs", "tags", BASELINE_TAG), "packed-refs"):
            path = os.path.join(gd, rel)
            if os.path.isfile(path):
                try:
                    return TIME_CAP - (time.time() - os.path.getmtime(path))
                except OSError:
                    continue
        rc, out, _ = git(root, "log", "-1", "--format=%ct", BASELINE_TAG)
        if rc == 0 and out.strip().isdigit():
            return TIME_CAP - (time.time() - int(out.strip()))
    except Exception:  # noqa: BLE001
        return None
    return None


def files_line(paths: list[str]) -> str:
    return "FILES: " + ", ".join(paths)
