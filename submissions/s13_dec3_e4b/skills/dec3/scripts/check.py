"""dec3/check.py: compile and import the changed files, restore broken ones, decide (checker).

    run_skill_script(skill_name="dec3", file_path="scripts/check.py")

Design section 3.5. No arguments (any are ignored). The FIRST line is the decision:

    SUBMIT NOW: 1 file(s) changed: pkg/mod.py (+2 -1), compiles and imports.
    SUBMIT NOW: no usable change (<what was restored>). Submit anyway.
    RETRY: <reason>

1. Idempotent: if the diff is unchanged since a SUBMIT NOW, that line is printed again and the
   round counter is not incremented.
2. Otherwise ``rounds += 1``; the call is FINAL when ``rounds >= 3``, less than 60 s are left
   (mtime of the baseline tag; only when the repo is ``/workspace``, i.e. on the scorer, as in
   MA3), or it comes from finish.py.
3. Changed files = the harness diff (``git add -N . && git diff <baseline>``) minus
   ``__pycache__``/``.pyc``; test files are stripped before grading, so they never count.
4. ``py_compile`` each changed library ``.py``; a file that fails is restored from the baseline
   at once (deleted if new) and the error line is recorded.
5. Then (if nothing failed to compile, or on the final call) ``import <module>`` for each changed
   module in a fresh interpreter (20 s each); a module that fails to import while its baseline
   imports is restored too.
6. Non-final: any restore or no usable change -> ``RETRY: <reason>``; else ``SUBMIT NOW``.
   Final: whatever still compiles is kept and the answer is always ``SUBMIT NOW``.

Reuses, from ``arms/MA3_e4b/skills/swe-check/scripts/check.py``: ``git`` / ``baseline_ref`` /
``harness_diff`` (via common.py), ``check_syntax`` (as ``compile_error``), ``module_name``,
``python_env`` / ``import_env`` and ``check_import``. Stdlib only. Never raises; exits 0.
"""
from __future__ import annotations

import importlib.util
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings

sys.dont_write_bytecode = True
warnings.simplefilter("ignore")

_HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


C = _load("dec3_skill_common", "common.py")

OUT_CAP = 1200
IMPORT_TIMEOUT = 20
MAX_IMPORTS = 4
SCRIPT_BUDGET = 90        # s: every subprocess of one call ends by then (eval timeout is 120 s)
FINAL_REMAINING = 60      # s: below this the call is final
SCORER_ROOT = "/workspace"  # the scorer's repo root (the dev runner uses another path)
RESERVED_MODULES = {"setup", "conftest", "noxfile", "tasks", "manage"}

_DEADLINE: float | None = None


def clamp_timeout(nominal: int) -> int:
    """``nominal`` seconds, shortened so the call ends before the deadline (0 = no time)."""
    if _DEADLINE is None:
        return int(nominal)
    return max(0, min(int(nominal), int(_DEADLINE - time.time())))


# ----------------------------------------------------------------------------- syntax


def compile_error(root: str, rel: str):
    """``(lineno, "SyntaxError: msg", offending line)`` for a file that does not compile, else
    None (MA3 ``check_syntax`` for one file)."""
    tmpdir = tempfile.mkdtemp(prefix="dec3-pyc-")
    try:
        py_compile.compile(os.path.join(root, rel), cfile=os.path.join(tmpdir, "x.pyc"), doraise=True)
        return None
    except py_compile.PyCompileError as exc:
        value = getattr(exc, "exc_value", None)
        kind = type(value).__name__ if value is not None else "SyntaxError"
        msg = str(getattr(value, "msg", "") or "").strip()
        if not msg:
            lines = [ln.strip() for ln in str(getattr(exc, "msg", exc)).splitlines() if ln.strip()]
            msg = lines[-1] if lines else "invalid syntax"
        lineno = int(getattr(value, "lineno", 0) or 0)
        if not lineno:
            m = re.search(r"line (\d+)", str(getattr(exc, "msg", "")))
            lineno = int(m.group(1)) if m else 0
        text = str(getattr(value, "text", "") or "").strip()
        if not text and lineno:
            src = C.read_text_file(os.path.join(root, rel)) or ""
            src_lines = src.split("\n")
            if 0 < lineno <= len(src_lines):
                text = src_lines[lineno - 1].strip()
        return lineno, f"{kind}: {msg}", text
    except Exception as exc:  # noqa: BLE001 - e.g. the file vanished: not a syntax error
        return None if not os.path.exists(os.path.join(root, rel)) else (0, f"{type(exc).__name__}: {exc}", "")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ----------------------------------------------------------------------------- import


def module_name(root: str, rel: str) -> str | None:
    """Dotted module for ``rel``, or None when the file is not importable (MA3 port)."""
    parts = rel.split("/")
    base = root
    if parts and parts[0] == "src" and len(parts) > 1:
        base = os.path.join(root, "src")
        parts = parts[1:]
    if not parts or not parts[-1].endswith(".py"):
        return None
    parts = list(parts)
    parts[-1] = parts[-1][:-3]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or any(not part.isidentifier() for part in parts):
        return None
    if parts[-1] in RESERVED_MODULES:
        return None
    if len(parts) == 1:
        return parts[0]
    current = base
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if not os.path.isdir(current) or not os.path.isfile(os.path.join(current, "__init__.py")):
            return None  # e.g. scripts/foo.py, docs_src/bar.py
    return ".".join(parts)


def import_env(root: str) -> dict:
    env = dict(os.environ)
    env["PYTHONSAFEPATH"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    entries = [os.path.join(root, "src"), root]
    if env.get("PYTHONPATH"):
        entries.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def check_import(root: str, module: str):
    """Import ``module`` in a fresh interpreter: None on success (or no time / timeout), else
    the last meaningful line of the traceback."""
    code = "import importlib, sys\nimportlib.import_module(sys.argv[1])\n"
    timeout = clamp_timeout(IMPORT_TIMEOUT)
    if timeout < 3:
        return None
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, module],
            cwd=root, capture_output=True, text=True, errors="replace",
            timeout=timeout, env=import_env(root),
        )
    except subprocess.TimeoutExpired:
        return None  # slow import: not evidence of a broken edit
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return None
    text = (proc.stdout or "") + (proc.stderr or "")
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    lines = [ln for ln in lines if not ln.startswith(('File "<string>"', "^"))]
    return lines[-1][:240] if lines else f"import failed with exit code {proc.returncode}"


def baseline_import_fails(root: str, module: str, tracked_changed: list[str]) -> bool:
    """Does ``module`` fail to import with every changed tracked file at its baseline content?
    The edited bytes are written back in all cases."""
    saved: dict[str, bytes] = {}
    try:
        for rel in tracked_changed:
            base = C.baseline_bytes(root, rel)
            path = os.path.join(root, rel)
            if base is None or not os.path.isfile(path):
                continue
            with open(path, "rb") as fh:
                saved[rel] = fh.read()
            with open(path, "wb") as fh:
                fh.write(base)
        return check_import(root, module) is not None
    finally:
        for rel, data in saved.items():
            try:
                with open(os.path.join(root, rel), "wb") as fh:
                    fh.write(data)
            except OSError:
                pass


# ---------------------------------------------------------------------------- restore


def prune_empty_dirs(root: str, path: str) -> None:
    root = os.path.abspath(root)
    path = os.path.abspath(path)
    while path != root and path.startswith(root + os.sep):
        try:
            if os.path.isdir(path) and not os.path.islink(path) and not os.listdir(path):
                os.rmdir(path)
            else:
                return
        except OSError:
            return
        path = os.path.dirname(path)


def restore(root: str, rel: str) -> None:
    """Put ``rel`` back to its baseline content (``git checkout <ref> -- rel``), or delete it
    when it is new."""
    path = os.path.join(root, rel)
    base = C.baseline_bytes(root, rel)
    if base is None:
        try:
            os.remove(path)
        except OSError:
            pass
        prune_empty_dirs(root, os.path.dirname(path))
        return
    rc, _, _ = C.git(root, "checkout", "-q", C.baseline_ref(root), "--", rel)
    if rc != 0:
        try:
            with open(path, "wb") as fh:
                fh.write(base)
        except OSError:
            pass


def numstat(root: str, paths: list[str]) -> dict[str, tuple[str, str]]:
    if not paths:
        return {}
    C.git(root, "add", "-N", ".")
    rc, out, _ = C.git(root, "diff", "--numstat", "--no-renames", C.baseline_ref(root), "--", *paths)
    C.git(root, "reset", "-q")
    stats: dict[str, tuple[str, str]] = {}
    if rc == 0:
        for line in out.splitlines():
            bits = line.split("\t")
            if len(bits) == 3:
                stats[bits[2]] = (bits[0], bits[1])
    return stats


# ------------------------------------------------------------------------------ decide


def clip(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."


def evaluate(root: str, final_flag: bool) -> tuple[str, list[str]]:
    """Run one check round; returns (first line, detail lines) and updates the state."""
    state = C.load_state(root)
    paths = C.changed_paths(root)
    sha = C.diff_sha(root, paths)
    if state.get("passed") and state.get("last_diff_sha") == sha and \
            str(state.get("last_line") or "").startswith("SUBMIT NOW"):
        return str(state["last_line"]), ["(unchanged since the last check)"]
    rounds = int(state.get("rounds") or 0) + 1
    # the time rule only on the scorer (root /workspace): the dev runner uses another root and a
    # dilated clock, where the tag's age would end every session early (as in MA3's check.py)
    remaining = C.remaining_seconds(root) if os.path.abspath(root) == SCORER_ROOT else None
    final = bool(final_flag) or rounds >= C.MAX_ROUNDS or (remaining is not None and remaining < FINAL_REMAINING)

    lib = [p for p in paths if not C.is_test_rel(p)]
    lib_py = [p for p in lib if p.endswith(".py") and os.path.isfile(os.path.join(root, p))]
    restored: list[tuple[str, str]] = []   # (path, reason)
    for rel in lib_py:
        err = compile_error(root, rel)
        if err is None:
            continue
        lineno, msg, text = err
        where = f" line {lineno}" if lineno else ""
        reason = f"{msg.split(':', 1)[0]} in {rel}{where}: {clip(msg.split(':', 1)[-1], 80)}"
        if text:
            reason += f" | {clip(text, 100)}"
        restore(root, rel)
        restored.append((rel, reason))
    syntax_failed = bool(restored)

    if not syntax_failed or final:
        tracked = set(C.tracked_files(root))
        left = [p for p in lib_py if p not in {r for r, _ in restored}
                and os.path.isfile(os.path.join(root, p))]
        tracked_changed = [p for p in left if p in tracked]
        checked = 0
        for rel in left:
            mod = module_name(root, rel)
            if not mod or checked >= MAX_IMPORTS:
                continue
            checked += 1
            err = check_import(root, mod)
            if err is None:
                continue
            if rel in tracked and baseline_import_fails(root, mod, tracked_changed):
                continue  # broken before the edit: not the patch's fault
            restore(root, rel)
            restored.append((rel, f"import {mod} failed: {clip(err, 160)}"))

    after = C.changed_paths(root)
    after_lib = [p for p in after if not C.is_test_rel(p)]
    usable = [p for p in after_lib if p.endswith(".py")]
    stats = numstat(root, after_lib)
    changed_txt = ", ".join(f"{p} (+{stats.get(p, ('?', '?'))[0]} -{stats.get(p, ('?', '?'))[1]})"
                            for p in after_lib)

    if usable and (final or not restored):
        line = f"SUBMIT NOW: {len(after_lib)} file(s) changed: {changed_txt}, compiles and imports."
        if restored:
            line += " Restored: " + "; ".join(r for _, r in restored)
    elif final:
        if restored:
            what = "restored: " + "; ".join(r for _, r in restored)
        elif after_lib:
            what = "only non-Python files changed: " + ", ".join(after_lib)
        elif after:
            what = "only test files changed"
        else:
            what = "no change was applied"
        line = f"SUBMIT NOW: no usable change ({clip(what, 400)}). Submit anyway."
    elif restored:
        line = f"RETRY: {restored[0][1]}; the file was restored to its original content."
    elif not after:
        line = "RETRY: no change was applied; copy old_string exactly from the view."
    elif not after_lib:
        line = "RETRY: only test files changed; edit the library code."
    else:
        line = "RETRY: only non-Python files changed (" + clip(", ".join(after_lib), 200) + \
               "); edit the Python library code."
    line = clip(line, 700)

    state["rounds"] = rounds
    state["last_line"] = line
    if line.startswith("SUBMIT NOW"):
        state["passed"] = True
        state["last_diff_sha"] = C.diff_sha(root, after)
    else:
        state["passed"] = False
        state["last_diff_sha"] = ""
    C.save_state(root, state)
    if rounds > C.MAX_ROUNDS:
        details = [f"Extra check after round {C.MAX_ROUNDS} (final)."]
    else:
        details = [f"Round {rounds} of {C.MAX_ROUNDS}{' (final)' if final else ''}."]
    if len(restored) > 1:
        details.append("Restored: " + "; ".join(r for _, r in restored[1:]))
    return line, details


def main(argv=None, final: bool = False) -> int:
    global _DEADLINE
    _DEADLINE = time.time() + SCRIPT_BUDGET
    try:
        root = C.find_repo_root()
        if not root:
            out = ("SUBMIT NOW: no git repository found from PWD; nothing to check. Submit anyway."
                   if final else "RETRY: ERROR no git repository found from PWD. "
                   "Call again: " + C.CALL_CHECK)
        else:
            line, details = evaluate(root, final)
            out = "\n".join([line] + details)
    except Exception as exc:  # noqa: BLE001 - never raise out of a skill script
        err = f"{type(exc).__name__}: {clip(str(exc), 160)}"
        out = (f"SUBMIT NOW: the check failed ({err}). Submit anyway." if final
               else f"RETRY: ERROR in check.py ({err}). Call again: " + C.CALL_CHECK)
    C.report(out, OUT_CAP)
    return 0


if __name__ == "__main__":
    main()
