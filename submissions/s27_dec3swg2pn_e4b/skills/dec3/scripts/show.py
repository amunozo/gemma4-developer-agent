"""dec3/show.py: print the saved files exactly as on disk, unnumbered (patcher, first call).

    run_skill_script(skill_name="dec3", file_path="scripts/show.py")

Design section 3.4 (a rewrite of DEC2's ``show.py``). Takes no arguments and ignores any.

* Targets: ``picks`` from ``.git/dec3/state.json``, else the top 2 ``candidates``, else
  ``NO FILES SAVED`` with the pick.py call.
* ``CHECK ALREADY PASSED`` when check.py passed and the diff has not changed since.
* One target that fits in 40,000 characters (whole output) is printed whole. Otherwise the
  targets share 28,000 characters fairly (share proportional to size, floor min(size, 8,000)); a
  file that fits its share is printed whole, the others are WINDOWED: the import header, then
  whole functions/classes in priority order (units touched by the current diff, units named in
  the query, locate.py's ranking, remaining methods of chosen classes, neighbours), printed in
  file order under ``### path, lines a-b: name``, then a ``Not shown in path: ...`` list with
  line ranges for read_file.
* Code is read from the WORKING TREE (round 2 sees round 1's edits) and printed verbatim inside
  fences, with no line numbers, so any copied span is an exact ``old_string`` for edit_file.

Stdlib only. Never raises; always exits 0.
"""
from __future__ import annotations

import ast
import difflib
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

SINGLE_CAP = 40_000   # whole output when one target is printed whole
SPLIT_CAP = 28_000    # whole output otherwise
FLOOR = 8_000         # minimum share of a file (or its whole size if smaller)
SECOND_MIN = 2_500    # least room left to the second pick when the first is printed whole
UNIT_MAX = 6_000      # a longer unit is shown as head + tail; a longer class is split in methods
WHOLE_UNIT_MAX = 14_000  # top-ranked long units up to this size print whole when budget allows
WHOLE_UNIT_LIMIT = 2  # at most this many long units printed whole per file
HEAD_KEEP = 4_000
TAIL_KEEP = 1_500
HEADER_MAX = 1_500    # the lines before the first def/class, else only the import statements
NOT_SHOWN_MAX = 800
MAX_TARGETS = 2

_DEF_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


# --------------------------------------------------------------------------------- reading


def read_lines(root: str, rel: str) -> list[str] | None:
    """Working-tree lines of ``rel`` (CRLF folded, as edit_file matches)."""
    text = C.read_text_file(os.path.join(root, rel))
    if text is None:
        return None
    text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def chars_of(lines: list[str], a: int, b: int) -> int:
    """Characters of 1-based inclusive lines a..b, newlines included."""
    return sum(len(x) + 1 for x in lines[a - 1:b])


# ----------------------------------------------------------------------------------- units


def _node_start(node) -> int:
    start = node.lineno
    for dec in getattr(node, "decorator_list", []) or []:
        start = min(start, getattr(dec, "lineno", start))
    return start


def _module_defs(tree) -> list:
    """Top-level defs/classes, also those nested in module-level if/try/with/match blocks."""
    out: list = []

    def walk(stmts, depth: int) -> None:
        for node in stmts:
            if isinstance(node, _DEF_TYPES):
                out.append(node)
            elif depth < 6 and (isinstance(node, (ast.If, ast.Try, ast.With, ast.AsyncWith))
                                or type(node).__name__ == "TryStar"):
                for fld in ("body", "orelse", "finalbody"):
                    walk(getattr(node, fld, None) or [], depth + 1)
                for handler in getattr(node, "handlers", None) or []:
                    walk(getattr(handler, "body", None) or [], depth + 1)
            elif depth < 6 and type(node).__name__ == "Match":
                for case in getattr(node, "cases", None) or []:
                    walk(case.body, depth + 1)

    walk(tree.body, 0)
    return sorted(out, key=lambda n: n.lineno)


def build_units(tree, lines: list[str]) -> tuple[list[dict], int | None]:
    """Units to choose from, and the first line of the first top-level def/class.

    A unit is ``{start, end, name, qualname, parent}``; a class longer than UNIT_MAX becomes a
    ``header`` unit (class line, docstring, attributes) plus one unit per member."""
    units: list[dict] = []
    first = None
    for node in _module_defs(tree):
        start, end = _node_start(node), int(node.end_lineno or node.lineno)
        first = start if first is None else min(first, start)
        is_class = isinstance(node, ast.ClassDef)
        if is_class and chars_of(lines, start, end) > UNIT_MAX:
            members = [m for m in node.body if isinstance(m, _DEF_TYPES)]
            if members:
                h_end = max(start, _node_start(members[0]) - 1)
                cls = {"start": start, "end": h_end, "name": node.name, "qualname": node.name,
                       "parent": None, "header": True, "class_end": end}
                units.append(cls)
                for m in members:
                    units.append({"start": _node_start(m), "end": int(m.end_lineno or m.lineno),
                                  "name": m.name, "qualname": f"{node.name}.{m.name}",
                                  "parent": node.name, "header": False})
                continue
        units.append({"start": start, "end": end, "name": node.name, "qualname": node.name,
                      "parent": None, "header": False})
    return units, first


def header_spans(tree, lines: list[str], first: int | None) -> list[tuple[int, int]]:
    """The lines before the first def/class if <= HEADER_MAX chars, else the import statements
    (merged across gaps of at most 2 lines)."""
    last = (first - 1) if first else len(lines)
    if last < 1:
        return []
    if chars_of(lines, 1, last) <= HEADER_MAX:
        return [(1, last)]
    spans: list[tuple[int, int]] = []
    for node in tree.body:
        if node.lineno > last:
            break
        has_import = isinstance(node, (ast.Import, ast.ImportFrom)) or (
            not isinstance(node, _DEF_TYPES)
            and any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(node)))
        if has_import:
            spans.append((node.lineno, min(last, int(node.end_lineno or node.lineno))))
    merged: list[tuple[int, int]] = []
    for a, b in spans:
        if merged and a - merged[-1][1] <= 3:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


# --------------------------------------------------------------------------------- render


def fenced(lines: list[str], a: int, b: int, fence: str) -> str:
    body = "\n".join(lines[a - 1:b])
    return f"{fence}python\n{body}\n{fence}"


def render_span(path: str, lines: list[str], a: int, b: int, label: str, fence: str) -> str:
    """One span under its ``###`` header; a span over UNIT_MAX chars is head + tail."""
    if chars_of(lines, a, b) <= UNIT_MAX or b - a < 4:
        return f"### {path}, lines {a}-{b}: {label}\n" + fenced(lines, a, b, fence)
    head_end, used = a, 0
    while head_end <= b and used + len(lines[head_end - 1]) + 1 <= HEAD_KEEP:
        used += len(lines[head_end - 1]) + 1
        head_end += 1
    head_end = max(a, head_end - 1)
    tail_start, used = b, 0
    while tail_start > head_end + 1 and used + len(lines[tail_start - 1]) + 1 <= TAIL_KEEP:
        used += len(lines[tail_start - 1]) + 1
        tail_start -= 1
    tail_start = min(b, tail_start + 1)
    if tail_start <= head_end + 1:
        return f"### {path}, lines {a}-{b}: {label}\n" + fenced(lines, a, b, fence)
    o_a, o_b = head_end + 1, tail_start - 1
    return (f"### {path}, lines {a}-{head_end}: {label} (start)\n" + fenced(lines, a, head_end, fence)
            + f"\n... {o_b - o_a + 1} lines omitted (read_file lines {o_a}-{o_b}) ...\n"
            + f"### {path}, lines {tail_start}-{b}: {label} (end)\n"
            + fenced(lines, tail_start, b, fence))


def frame_line(path: str, lines: list[str], whole: bool) -> str:
    n = len(lines)
    if whole:
        head = f"=== {path} ({n} lines, whole file) ==="
    else:
        m = chars_of(lines, 1, n)
        head = f"=== {path} ({n} lines, {m} chars; only the parts below are shown) ==="
    return (head + f'\nUse filepath="{path}" in edit_file. '
            "The code is exactly as on disk, without line numbers.")


def render_whole(path: str, lines: list[str]) -> str:
    fence = C.fence_for("\n".join(lines))
    return frame_line(path, lines, True) + "\n" + fenced(lines, 1, len(lines), fence)


# ----------------------------------------------------------------------------- priorities


def changed_lines(root: str, rel: str, lines: list[str]) -> set[int]:
    """1-based working-tree lines that differ from the baseline (a deletion marks its
    neighbours); every line when the file is new."""
    base = C.baseline_text(root, rel)
    if base is None:
        return set()
    old = base.replace("\r\n", "\n").split("\n")
    if old and old[-1] == "":
        old.pop()
    if old == lines:
        return set()
    out: set[int] = set()
    sm = difflib.SequenceMatcher(None, old, lines, autojunk=False)
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if j2 > j1:
            out.update(range(j1 + 1, j2 + 1))
        else:
            out.update({max(1, j1), min(len(lines), j1 + 1)})
    return out


def mention_names(state: dict) -> set[str]:
    names: set[str] = set()
    for m in state.get("mentions") or []:
        if not isinstance(m, str) or not m.strip():
            continue
        m = m.strip()
        parts = [p for p in m.split(".") if p]
        names.add(m)
        if parts:
            names.add(parts[-1])
        if len(parts) >= 2:
            names.add(".".join(parts[-2:]))
    return names


def order_units(units: list[dict], rel: str, state: dict, changed: set[int]) -> list[int]:
    """Unit indices in priority order (design 3.4, plus neighbours as a last resort)."""
    order: list[int] = []

    def add(i: int) -> None:
        if i not in order:
            order.append(i)

    # 1. units overlapping the current diff
    for i, u in enumerate(units):
        if any(u["start"] <= ln <= u["end"] for ln in changed):
            add(i)
    # 2. units named in the query
    names = mention_names(state)
    if names:
        for i, u in enumerate(units):
            if u["name"] in names or u["qualname"] in names:
                add(i)
    # 3. locate.py's unit ranking for this file (nested qualnames map to their enclosing unit)
    for lu in state.get("units") or []:
        if not isinstance(lu, dict) or lu.get("path") != rel:
            continue
        q = str(lu.get("qualname") or "")
        best, best_len = None, -1
        for i, u in enumerate(units):
            uq = u["qualname"]
            if (q == uq or q.startswith(uq + ".")) and len(uq) > best_len:
                best, best_len = i, len(uq)
        if best is not None:
            add(best)
    # 4. remaining methods of the classes already chosen
    chosen_classes = {units[i]["parent"] or (units[i]["name"] if units[i]["header"] else None)
                      for i in order}
    chosen_classes.discard(None)
    for i, u in enumerate(units):
        if u["parent"] in chosen_classes:
            add(i)
    # 5. neighbours of what is chosen, else file order
    anchors = [units[i]["start"] for i in order]
    rest = [i for i in range(len(units)) if i not in order]
    if anchors:
        rest.sort(key=lambda i: (min(abs(units[i]["start"] - a) for a in anchors), units[i]["start"]))
    for i in rest:
        add(i)
    return order


# ------------------------------------------------------------------------------- windowed


def render_windowed(root: str, rel: str, lines: list[str], share: int, state: dict) -> str:
    """At most ``share`` characters of ``rel``: header, chosen units in file order, not-shown."""
    text = "\n".join(lines)
    fence = C.fence_for(text)
    frame = frame_line(rel, lines, False)
    changed = changed_lines(root, rel, lines)
    try:
        tree = ast.parse(text)
        units, first = build_units(tree, lines)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        tree, units, first = None, [], None
    if not units:
        return render_line_windows(rel, lines, share, changed, frame, fence)
    budget = share - len(frame) - 1 - min(NOT_SHOWN_MAX, max(0, share // 10)) - 2
    pieces: list[tuple[int, str]] = []  # (start line, rendered text)
    for a, b in header_spans(tree, lines, first):
        piece = render_span(rel, lines, a, b, "imports" if (a, b) != (1, (first or 1) - 1) else
                            "module header", fence)
        if len(piece) + 2 <= budget:
            pieces.append((a, piece))
            budget -= len(piece) + 2
    chosen: set[int] = set()
    header_of = {u["name"]: i for i, u in enumerate(units) if u["header"]}
    whole_long_used = 0
    for i in order_units(units, rel, state, changed):
        if budget < 150:
            break
        if i in chosen:
            continue
        u = units[i]
        need = [i]
        if u["parent"] and header_of.get(u["parent"]) is not None and header_of[u["parent"]] not in chosen:
            need.insert(0, header_of[u["parent"]])
        rendered = []
        used_long = False
        for j in need:
            uj = units[j]
            lbl = uj["qualname"] + (" (class header)" if uj["header"] else "")
            u_chars = chars_of(lines, uj["start"], uj["end"])
            if (not uj["header"] and whole_long_used < WHOLE_UNIT_LIMIT
                    and UNIT_MAX < u_chars <= WHOLE_UNIT_MAX and u_chars + 120 <= budget):
                r_txt = f"### {rel}, lines {uj['start']}-{uj['end']}: {lbl}\n" + fenced(lines, uj["start"], uj["end"], fence)
                used_long = True
            else:
                r_txt = render_span(rel, lines, uj["start"], uj["end"], lbl, fence)
            rendered.append((uj["start"], r_txt))
        cost = sum(len(r) + 2 for _, r in rendered)
        if cost > budget and used_long:
            rendered = [(units[j]["start"], render_span(rel, lines, units[j]["start"], units[j]["end"],
                                                        units[j]["qualname"] + (" (class header)" if units[j]["header"] else ""),
                                                        fence)) for j in need]
            cost = sum(len(r) + 2 for _, r in rendered)
            used_long = False
        if cost > budget:
            continue
        if used_long:
            whole_long_used += 1
        for j, r in zip(need, rendered):
            chosen.add(j)
            pieces.append(r)
        budget -= cost
    pieces.sort(key=lambda p: p[0])
    # not shown: whole classes with nothing shown, else unshown members; priority order
    missing: list[str] = []
    for i in order_units(units, rel, state, changed):
        u = units[i]
        if i in chosen:
            continue
        if u["header"]:
            members = [j for j, m in enumerate(units) if m["parent"] == u["name"]]
            if not any(j in chosen for j in members):
                missing.append(f"{u['name']} ({u['start']}-{u['class_end']})")
            continue
        if u["parent"] and header_of.get(u["parent"]) is not None and header_of[u["parent"]] not in chosen:
            continue  # listed as the whole class
        missing.append(f"{u['qualname']} ({u['start']}-{u['end']})")
    out = [frame] + [p for _, p in pieces]
    if missing:
        prefix = f"Not shown in {rel}: "
        room = min(NOT_SHOWN_MAX, max(120, share - sum(len(x) + 1 for x in out))) - len(prefix) - 5
        listed, used = [], 0
        for m in missing:
            if used + len(m) + 2 > room:
                break
            listed.append(m)
            used += len(m) + 2
        tail = ", ..." if len(listed) < len(missing) else ""
        out.append(prefix + ", ".join(listed) + tail)
    return "\n".join(out)


def render_line_windows(rel: str, lines: list[str], share: int, changed: set[int], frame: str,
                        fence: str) -> str:
    """Fallback when the file does not parse or has no def/class: plain line windows around
    the changed lines, then from the top."""
    ns_reserve = min(NOT_SHOWN_MAX, max(0, share // 10))
    budget = max(0, share - len(frame) - 1 - ns_reserve - 2)
    wanted: list[tuple[int, int]] = []
    for ln in sorted(changed):
        wanted.append((max(1, ln - 15), min(len(lines), ln + 15)))
    for a in range(1, len(lines) + 1, 60):
        wanted.append((a, min(len(lines), a + 59)))
    overhead = len(rel) + 2 * len(fence) + 45
    spans: list[tuple[int, int]] = []
    for a, b in wanted:
        merged = sorted(spans + [(a, b)])
        flat: list[tuple[int, int]] = []
        for x, y in merged:
            if flat and x <= flat[-1][1] + 1:
                flat[-1] = (flat[-1][0], max(flat[-1][1], y))
            else:
                flat.append((x, y))
        cost = sum(chars_of(lines, x, y) + overhead for x, y in flat)
        if cost > budget:
            continue
        spans = flat
    out = [frame]
    for a, b in spans:
        out.append(f"### {rel}, lines {a}-{b}: lines {a}-{b}\n" + fenced(lines, a, b, fence))
    shown = {ln for a, b in spans for ln in range(a, b + 1)}
    gaps, cur = [], None
    for ln in range(1, len(lines) + 1):
        if ln not in shown:
            cur = [ln, ln] if cur is None else [cur[0], ln]
        elif cur is not None:
            gaps.append(cur)
            cur = None
    if cur is not None:
        gaps.append(cur)
    if gaps:
        room = min(NOT_SHOWN_MAX, max(0, share - sum(len(x) + 1 for x in out)))
        if room >= 30:
            out.append((f"Not shown in {rel}: " + ", ".join(f"lines {a}-{b}" for a, b in gaps))[:room])
    return "\n".join(out)


# ---------------------------------------------------------------------------------- budget


def fair_shares(needs: list[int], budget: int) -> list[int]:
    """Water-filling: share_i proportional to need_i, at least min(need_i, FLOOR), at most need_i."""
    n = len(needs)
    fixed: dict[int, float] = {}
    while len(fixed) < n:
        free = [i for i in range(n) if i not in fixed]
        room = budget - sum(fixed.values())
        total = sum(needs[i] for i in free) or 1
        prop = {i: room * needs[i] / total for i in free}
        over = [i for i in free if prop[i] >= needs[i]]
        if over:
            for i in over:
                fixed[i] = needs[i]
            continue
        under = [i for i in free if prop[i] < min(needs[i], FLOOR)]
        if under:
            for i in under:
                fixed[i] = min(needs[i], FLOOR)
            continue
        fixed.update(prop)
    return [int(fixed[i]) for i in range(n)]


# ------------------------------------------------------------------------------------ main


def footer(state: dict) -> str:
    rounds = int(state.get("rounds") or 0)
    r = min(rounds + 1, C.MAX_ROUNDS)
    last = str(state.get("last_line") or "").strip().split("\n")[0][:450] or "none yet"
    note = " (last round)" if r >= C.MAX_ROUNDS else ""
    return f"Round {r} of {C.MAX_ROUNDS}{note}. Last check: {last}"


SIG_MAX = 1_500       # whole "defined in other files" block
SIG_LINE_MAX = 300    # one signature
SIG_FILES_MAX = 1_500 # files scanned for definitions
SIG_SECONDS = 4.0
SIG_TOTAL_SECONDS = 7.0     # whole block: index + parsing the files of the listed definitions
SIG_PARSE_CHARS = 1_500_000 # source parsed for signatures in one call (memory bound)

_SIG_INDEX_CACHE: dict = {}

_SIG_SKIP = {"__init__", "get", "set", "append", "extend", "items", "keys", "values", "join",
             "format", "update", "pop", "copy", "add", "split", "strip", "replace", "encode",
             "decode", "startswith", "endswith", "lower", "upper", "read", "write", "close",
             "print", "len", "str", "int", "float", "bool", "list", "dict", "tuple", "super",
             "isinstance", "issubclass", "getattr", "setattr", "hasattr", "type", "range",
             "enumerate", "zip", "sorted", "any", "all", "min", "max", "sum", "repr", "open",
             "iter", "next", "map", "filter", "cast", "main", "run", "insert", "remove",
             "index", "count", "sort", "clear", "setdefault", "warn", "group", "match"}


def _sig_index(root: str, skip: set) -> dict:
    """name -> list of (rel, owner class or '', line) for defs outside ``skip`` files (built once
    per call of the script: the two-pass view asks for it twice)."""
    key = (root, tuple(sorted(skip)))
    if key not in _SIG_INDEX_CACHE:
        _SIG_INDEX_CACHE[key] = _sig_index_build(root, skip)
    return _SIG_INDEX_CACHE[key]


def _sig_index_build(root: str, skip: set) -> dict:
    import re
    import time
    t0 = time.time()
    rx = re.compile(r"^([ \t]*)(?:async[ \t]+)?def[ \t]+([A-Za-z_]\w*)[ \t]*\(")
    rc = re.compile(r"^([ \t]*)class[ \t]+([A-Za-z_]\w*)")
    index: dict = {}
    n = 0
    for rel in C.tracked_py(root):
        if rel in skip or C.is_test_rel(rel) or C.is_non_source_rel(rel):
            continue
        n += 1
        if n > SIG_FILES_MAX or time.time() - t0 > SIG_SECONDS:
            break
        text = C.read_text_file(os.path.join(root, rel))
        if not text or len(text) > 600_000:
            continue
        lines = text.split("\n")
        classes: list = []  # (indent, name)
        for i, line in enumerate(lines):
            if "def " not in line and "class " not in line:
                continue
            mc = rc.match(line)
            if mc:
                ind = len(mc.group(1).expandtabs(4))
                classes = [c for c in classes if c[0] < ind] + [(ind, mc.group(2))]
                continue
            m = rx.match(line)
            if not m:
                continue
            ind = len(m.group(1).expandtabs(4))
            classes = [c for c in classes if c[0] < ind]
            name = m.group(2)
            if name.startswith("__") and name != "__init__":
                continue
            owner = classes[-1][1] if classes and classes[-1][0] < ind else ""
            if ind > 0 and not owner:
                continue  # nested function
            key = owner if name == "__init__" else name
            if not key:
                continue
            index.setdefault(key, []).append((rel, owner, i + 1))
    return index


def _sig_text(root: str, rel: str, lineno: int, cache: dict) -> str:
    """``name(parameters) -> result`` of the def at ``lineno``, annotations kept, the extra
    arguments of ``Annotated[...]`` (documentation strings) dropped. '' when unavailable."""
    if rel not in cache:
        text = C.read_text_file(os.path.join(root, rel))
        used = cache.get("//chars", 0) + len(text or "")
        if used > SIG_PARSE_CHARS:
            cache[rel] = None  # memory bound reached: say nothing about this file
            return ""
        cache["//chars"] = used
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                cache[rel] = ast.parse(text or "")
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            cache[rel] = None
    tree = cache[rel]
    if tree is None:
        return ""

    class _Short(ast.NodeTransformer):
        def visit_Subscript(self, node):
            self.generic_visit(node)
            base = node.value
            nm = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
            if nm == "Annotated" and isinstance(node.slice, ast.Tuple) and node.slice.elts:
                return node.slice.elts[0]
            return node

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno == lineno:
            args = _Short().visit(node.args)
            ast.fix_missing_locations(args)
            sig = node.name + "(" + ast.unparse(args) + ")"
            if node.returns is not None:
                sig += " -> " + ast.unparse(node.returns)
            sig = " ".join(sig.split())
            if len(sig) > SIG_LINE_MAX:
                # too long with annotations: keep the parameter names and defaults only
                for sub in ast.walk(args):
                    if isinstance(sub, ast.arg):
                        sub.annotation = None
                sig = " ".join((node.name + "(" + ast.unparse(args) + ")").split())
            if len(sig) > SIG_LINE_MAX:
                sig = sig[: SIG_LINE_MAX - 5] + " ...)"
            return sig
    return ""


def signature_block(root: str, state: dict, files, shown: str, limit: int = SIG_MAX) -> str:
    """Signatures of functions, methods and classes that the shown code calls and that are
    defined in other files of the repository (the patcher cannot see those files)."""
    import re
    import time
    t0 = time.time()
    try:
        skip = {rel for rel, _ in files}
        local = set()
        for _, lines in files:
            for line in lines:
                m = re.match(r"\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)", line)
                if m:
                    local.add(m.group(1))
        counts: dict = {}
        for m in re.finditer(r"(?<![\w])([A-Za-z_]\w*)\s*\(", shown):
            name = m.group(1)
            start = m.start(1)
            attr = start > 0 and shown[start - 1] == "."
            if name in local or name.startswith("__") or len(name) < 4:
                continue
            if name in _SIG_SKIP and not (attr and name in ("print", "warn", "run")):
                continue
            if shown[max(0, start - 4):start] in ("def ", "ass "):
                continue
            counts[(name, attr)] = counts.get((name, attr), 0) + 1
        if not counts:
            return ""
        index = _sig_index(root, skip)
        query = str(state.get("query") or "")
        cache: dict = {}
        cands = []
        for (name, attr), cnt in counts.items():
            defs = index.get(name) or []
            if len(defs) > 1:
                # a method call can only mean a method, a plain call a function or a class
                defs = [d for d in defs if bool(d[1]) == attr or (not attr and d[1] == name)]
            if len(defs) != 1:
                continue  # unknown or ambiguous: say nothing
            in_query = 0 if re.search(r"(?<![\w])" + re.escape(name) + r"(?![\w])", query) else 1
            cands.append((in_query, -cnt, name, defs[0]))
        cands.sort(key=lambda c: c[:3])
        rows, seen = [], set()
        for in_query, ncnt, name, (rel, owner, lineno) in cands[:40]:
            if (rel, lineno) in seen:
                continue
            seen.add((rel, lineno))
            if time.time() - t0 > SIG_TOTAL_SECONDS:
                break
            sig = _sig_text(root, rel, lineno, cache)
            if not sig or (sig.count(",") == 0 and "=" not in sig):
                continue  # nothing to learn from a one-argument signature
            if sig.startswith("__init__("):
                sig = owner + sig[len("__init__"):]
            elif owner:
                sig = owner + "." + sig
            rows.append((in_query, ncnt, name, f"- {rel}: {sig}"))
        if not rows:
            return ""
        rows.sort()
        head = ("Signatures of things the code above calls that are defined in other files "
                "(for reference; their parameters are exactly these):")
        out, size = [head], len(head)
        for _, _, _, line in rows:
            if size + 1 + len(line) > min(limit, SIG_MAX):
                continue
            out.append(line)
            size += 1 + len(line)
        return "\n".join(out) if len(out) > 1 else ""
    except Exception:  # noqa: BLE001 - the view must never fail because of this block
        return ""


def run(argv) -> tuple[str, int]:
    root = C.find_repo_root()
    if not root:
        return "ERROR: no git repository found from PWD. Call again: " + C.CALL_SHOW, SPLIT_CAP
    state = C.load_state(root)
    if state.get("passed") and state.get("last_diff_sha") and \
            C.diff_sha(root) == state.get("last_diff_sha"):
        return "CHECK ALREADY PASSED: do not edit. Reply: DONE", SPLIT_CAP
    picks = [p for p in (state.get("picks") or []) if isinstance(p, str) and p]
    targets = picks or [c for c in (state.get("candidates") or []) if isinstance(c, str)][:MAX_TARGETS]
    files: list[tuple[str, list[str]]] = []
    for rel in targets[:MAX_TARGETS]:
        lines = read_lines(root, rel)
        if lines is not None:
            files.append((rel, lines))
    if not files:
        return ("NO FILES SAVED. Save the file to fix first: " + C.CALL_PICK), SPLIT_CAP
    foot = footer(state)
    if len(files) == 1:
        whole = render_whole(*files[0])
        room = SINGLE_CAP - len(whole) - 1 - len(foot)
        if room >= 0:
            # the file fits whole (as in the base view): the block only takes the room left
            sig = signature_block(root, state, files, whole, limit=room - 1)
            extra = (sig + "\n") if sig else ""
            return whole + "\n" + extra + foot, SINGLE_CAP
    needs = [len(render_whole(rel, lines)) for rel, lines in files]

    def body_for(reserve: int, first_whole: bool = True) -> str:
        budget = SPLIT_CAP - len(foot) - 1 - 2 * len(files) - reserve
        shares = fair_shares(needs, budget)
        if first_whole and len(files) == 2 and needs[0] > shares[0] \
                and needs[0] <= budget - SECOND_MIN:
            # the first pick fits whole: print it whole and window the second into what is left
            shares = [needs[0], budget - needs[0]]
        parts = []
        for (rel, lines), need, share in zip(files, needs, shares):
            if need <= share:
                parts.append(render_whole(rel, lines))
            else:
                parts.append(render_windowed(root, rel, lines, share, state))
        return "\n\n".join(parts)

    body = body_for(0)  # the base view
    sig = signature_block(root, state, files, body)
    if sig:
        # make room for this block, but never knock a fitting first pick out of whole mode
        reserve = len(sig) + 1
        base_budget = SPLIT_CAP - len(foot) - 1 - 2 * len(files)
        if len(files) == 2:
            min_second = min(needs[1], SECOND_MIN)
            if needs[0] <= base_budget - min_second:
                max_reserve = max(0, base_budget - min_second - needs[0])
                reserve = min(reserve, max_reserve)
        if reserve >= 160:
            body = body_for(reserve)
            sig = signature_block(root, state, files, body, limit=reserve - 1)
        else:
            sig = ""
    extra = (sig + "\n") if sig else ""
    out = body + "\n" + extra + foot
    if len(out) > SPLIT_CAP:
        # a window ran past its share: the base view, so that the round line is never cut off
        base_body = body_for(0, first_whole=False)
        out = base_body + "\n" + foot
        if len(out) > SPLIT_CAP:
            keep = max(0, SPLIT_CAP - len(foot) - 25)
            out = base_body[:keep] + "\n... (view trimmed)\n" + foot
    return out, SPLIT_CAP


def main(argv=None) -> int:
    argv = sys.argv if argv is None else argv
    try:
        out, cap = run(argv)
    except Exception as exc:  # noqa: BLE001 - never raise out of a skill script
        out, cap = (f"ERROR: show.py failed ({type(exc).__name__}: {str(exc)[:200]}). "
                    "Call again: " + C.CALL_SHOW), SPLIT_CAP
    C.report(out, cap)
    return 0


if __name__ == "__main__":
    main()
