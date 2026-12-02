"""dec3/pick.py: save the one or two files the patcher will see (locator, second call).

    run_skill_script(skill_name="dec3", file_path="scripts/pick.py",
                     args={"files": "<path/one.py>,<path/two.py>"})

Design section 3.3. Every item goes through ``common.split_items`` (C2) and
``common.resolve_path`` (C4); the first two that resolve to a tracked, non-test text file of at most
400,000 characters are saved as ``picks`` in ``.git/dec3/state.json``. A ``docs_src/`` (or any
other tracked) file is accepted when named: it is the escape hatch for issues whose file is not in
locate.py's top 8. Re-picking is allowed until the first check.py call.

Prints ``SAVED: ...`` lines and ``Now reply exactly: FILES: ...``, or ``NOT FOUND: ...`` with the
closest paths, the candidate list and the literal call. Never raises; always exits 0.
"""
from __future__ import annotations

import importlib.util
import os
import sys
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

MAX_PICKS = 2
MAX_CHARS = 400_000
OUT_CAP = 2000


def _file_info(root: str, rel: str):
    """``(lines, chars)`` of a tracked text file in the working tree, else an error string."""
    path = os.path.join(root, rel)
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return "it does not exist in the working tree"
    if not C.is_text_bytes(data):
        return "it is not a text file"
    text = data.decode("utf-8", "replace")
    if len(text) > MAX_CHARS:
        return f"it is too large ({C.fmt_int(len(text))} chars)"
    lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    return lines, len(text)


def run(argv) -> str:
    root = C.find_repo_root()
    if not root:
        return "ERROR: no git repository found from PWD. Call again: " + C.CALL_PICK
    state = C.load_state(root)
    old = [p for p in (state.get("picks") or []) if isinstance(p, str) and p]
    if old and int(state.get("rounds") or 0) >= 1:
        return (f"KEPT: {', '.join(old)} (the files cannot change after the first check)\n"
                f"Now reply exactly: {C.files_line(old)}")
    items = C.split_items(C.one_value(C.parse_args(argv), "files"))
    if not items:
        return "ERROR: no file path given. Call exactly: " + C.CALL_PICK
    saved: list[tuple[str, int, int]] = []
    problems: list[str] = []
    for item in items:
        if len(saved) >= MAX_PICKS:
            break
        rel, close = C.resolve_path(root, item)
        if rel is None:
            hint = f" (closest: {', '.join(close)})" if close else ""
            problems.append(f"NOT FOUND: {item}{hint}")
            continue
        if C.is_test_rel(rel):
            problems.append(f"REFUSED: {rel} is a test file; tests are replaced before grading")
            continue
        if any(rel == s[0] for s in saved):
            continue
        info = _file_info(root, rel)
        if isinstance(info, str):
            problems.append(f"REFUSED: {rel}: {info}")
            continue
        saved.append((rel, info[0], info[1]))
    if not saved:
        out = problems or [f"NOT FOUND: {', '.join(items)}"]
        if not out[0].startswith("NOT FOUND"):
            out.insert(0, f"NOT FOUND: no usable file among: {', '.join(items)}")
        cands = [c for c in (state.get("candidates") or []) if isinstance(c, str)]
        if cands:
            out.append("Candidates: " + ", ".join(cands))
        out.append("Call again with a path copied from the candidates: " + C.CALL_PICK)
        return "\n".join(out)
    picks = [s[0] for s in saved]
    state["picks"] = picks
    C.save_state(root, state)
    out = [f"SAVED: {rel} ({C.fmt_int(n)} lines, {C.fmt_int(c)} chars)" for rel, n, c in saved]
    out += [("IGNORED: " + p[len("NOT FOUND: "):] + " was not found") if p.startswith("NOT FOUND: ")
            else p.replace("REFUSED: ", "IGNORED: ", 1) for p in problems]
    out.append(f"Now reply exactly: {C.files_line(picks)}")
    return "\n".join(out)


def main(argv=None) -> int:
    argv = sys.argv if argv is None else argv
    try:
        out = run(argv)
    except Exception as exc:  # noqa: BLE001 - never raise out of a skill script
        out = f"ERROR: pick.py failed ({type(exc).__name__}: {str(exc)[:200]}). Call again: " + C.CALL_PICK
    C.report(out, OUT_CAP)
    return 0


if __name__ == "__main__":
    main()
