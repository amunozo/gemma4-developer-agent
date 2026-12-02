"""dec3/locate.py: rank the candidate files for an issue from a short query (locator, first call).

    run_skill_script(skill_name="dec3", file_path="scripts/locate.py",
                     args={"query": "<the issue title and the names it mentions>"})

Port of ``notes/navigation_2026-11-04/localize/locate.py`` (the project's BM25 localizer, level L1:
function-level BM25 plus name, file and traceback-frame mention bonuses; ``graph=False``). Changes
for DEC3 (design section 3.2):

* the index is built from baseline-TRACKED ``.py`` files only (``common.tracked_py``, C6), minus
  tests, ``docs``, ``docs_src``, ``examples`` and ``benchmarks``: the ADK wrapper
  ``.adk_exec_<hex>.py`` in the repo root embeds these scripts and must never be ranked;
* the query is one string in whatever shape ADK delivers it (``common.one_value``, C1);
* ``main`` prints at most 8 files with up to 4 best units each (<= 6,000 chars), saves the query,
  its mentions, the candidates and the top-60 units in ``.git/dec3/state.json``, and answers
  ``ALREADY PICKED`` when files were already saved (a restart).

Stdlib only. Never raises; always exits 0.
"""
from __future__ import annotations

import ast
import importlib.util
import math
import os
import re
import sys
import time
import warnings

sys.dont_write_bytecode = True
warnings.simplefilter("ignore")

_HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name: str, filename: str):
    """Load a sibling module by path (a module called ``common`` may already be imported)."""
    spec = importlib.util.spec_from_file_location(name, os.path.join(_HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


C = _load("dec3_skill_common", "common.py")

OUT_CAP = 6000
TOP_FILES = 8
UNITS_PER_FILE = 4
STATE_UNITS = 60

# ----------------------------------------------------------------------------- fixed constants
SKIP_DIRS = {'.git', 'build', 'dist', 'site-packages', '.venv', 'venv', '.tox', 'node_modules',
             '__pycache__'}
TEST_DIRS = {'tests', 'test', 'testing'}
NON_SOURCE_DIRS = {'docs', 'docs_src', 'examples', 'benchmarks'}
MAX_FILE_BYTES = 1_000_000

K1 = 1.2
B = 0.75
W_NAME = 3        # unit name
W_CONTEXT = 2     # enclosing class / qualname prefix and module path
W_BODY = 1        # signature, docstring, body identifiers, string literals
BONUS_NAME = 0.5  # unit name or qualname mentioned in the query
BONUS_FILE = 0.3  # its file or module mentioned
BONUS_FRAME = 0.5  # a traceback frame names this unit
FILE_MENTION_BONUS = 0.3
GRAPH_WEIGHT = 0.3
MAX_CALL_TARGETS = 5

KEYWORDS = {'false', 'none', 'true', 'and', 'as', 'assert', 'async', 'await', 'break', 'class',
            'continue', 'def', 'del', 'elif', 'else', 'except', 'finally', 'for', 'from', 'global',
            'if', 'import', 'in', 'is', 'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return',
            'try', 'while', 'with', 'yield'}
STOPWORDS = {'a', 'an', 'the', 'of', 'to', 'on', 'at', 'by', 'be', 'been', 'being', 'it', 'its',
             'this', 'that', 'these', 'those', 'there', 'here', 'we', 'you', 'he', 'she', 'they',
             'them', 'me', 'my', 'our', 'your', 'do', 'does', 'did', 'are', 'was', 'were', 'am',
             'has', 'have', 'had', 'but', 'so', 'than', 'too', 'very', 'just', 'also', 'into',
             'about', 'when', 'where', 'which', 'who', 'what', 'why', 'how', 'all', 'any', 'some',
             'can', 'could', 'should', 'would', 'will', 'shall', 'may', 'might', 'must', 'only',
             'such', 'then', 'there', 'their', 'his', 'her', 'us', 'self', 'cls'}
DROP = KEYWORDS | STOPWORDS

_WORD_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_CAMEL_RE = re.compile(r'[A-Z]?[a-z]+|[A-Z]+(?![a-z])')
_BACKTICK_RE = re.compile(r'`([^`\n]+)`')
_DOTTED_RE = re.compile(r'(?<![\w.])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+')
_PATH_RE = re.compile(r'[\w./\\-]*\w\.py\b')
_FRAME_RE = re.compile(r'File "([^"\n]+)", line (\d+), in ([\w<>.]+)')
# a backticked span names code when it is one (dotted) name, optionally a call / def / decorator
_SPAN_NAME_RE = re.compile(r'^(?:@|(?:async\s+)?def\s+|class\s+)?([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*(?:\(.*\))?\s*:?$')

_TOKEN_CACHE: dict[str, list[str]] = {}


# ----------------------------------------------------------------------------- tokens
def ident_tokens(tok: str) -> list[str]:
    """Lowercased snake_case / CamelCase pieces of one identifier, plus the full identifier."""
    r = _TOKEN_CACHE.get(tok)
    if r is not None:
        return r
    pieces: list[str] = []
    for part in tok.split('_'):
        if part:
            pieces.extend(p.lower() for p in (_CAMEL_RE.findall(part) or [part]))
    out = [p for p in pieces if len(p) >= 2 and p not in DROP and not p.isdigit()]
    if len(pieces) > 1:
        full = tok.strip('_').lower()
        if len(full) >= 2 and full not in DROP:
            out.append(full)
    if len(_TOKEN_CACHE) < 500_000:
        _TOKEN_CACHE[tok] = out
    return out


def tokenize(text: str) -> list[str]:
    out: list[str] = []
    for tok in _WORD_RE.findall(text):
        out.extend(ident_tokens(tok))
    return out


# ----------------------------------------------------------------------------- paths
def _comps(path: str) -> list[str]:
    return [p for p in path.replace('\\', '/').split('/') if p not in ('', '.')]


def is_test_path(path: str) -> bool:
    parts = _comps(path)
    if not parts:
        return False
    base = parts[-1]
    return any(p in TEST_DIRS for p in parts[:-1]) or base.startswith('test_') \
        or base.endswith('_test.py') or base == 'conftest.py'


def path_matches(mention_comps: list[str], file_comps: list[str]) -> bool:
    """A mentioned path names a repo file when their last min(2, shortest) components agree."""
    n = min(2, len(mention_comps), len(file_comps))
    return n > 0 and mention_comps[-n:] == file_comps[-n:]


def module_comps(relpath: str) -> list[str]:
    parts = _comps(relpath)
    parts[-1] = parts[-1][:-3]
    if parts[-1] == '__init__' and len(parts) > 1:
        parts = parts[:-1]
    return parts



def iter_source_files(root: str):
    """Yields (relpath, abspath) of tracked non-test, non-docs .py files, sorted (C6)."""
    for rel in sorted(C.tracked_py(root)):
        comps = _comps(rel)
        if not comps or is_test_path(rel):
            continue
        if any(p in SKIP_DIRS or p in TEST_DIRS or p in NON_SOURCE_DIRS for p in comps[:-1]):
            continue
        path = os.path.join(root, rel)
        if os.path.isfile(path):
            yield rel, path


# ----------------------------------------------------------------------------- index
class Unit:
    __slots__ = ('fid', 'lineno', 'end_lineno', 'kind', 'name', 'qualname', 'sig', 'doc',
                 'calls', 'body', 'strings', 'dl', 'tf')

    def __init__(self, fid, node, kind, qualname):
        self.fid = fid
        self.lineno = node.lineno
        self.end_lineno = node.end_lineno
        self.kind = kind
        self.name = node.name
        self.qualname = qualname
        self.calls: set = set()
        self.body: list = []      # identifiers (W_BODY)
        self.strings: list = []   # string literals and docstring (W_BODY)
        self.doc = ''
        self.sig = ''
        self.dl = 0
        self.tf: dict = {}


_DEF_KIND = {ast.FunctionDef: 'function', ast.AsyncFunctionDef: 'async_function', ast.ClassDef: 'class'}
_STMT_FIELDS = ('body', 'orelse', 'finalbody', 'handlers', 'cases')


def _dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f'{inner}.{node.attr}' if inner else node.attr
    if isinstance(node, ast.Subscript):
        return _dotted(node.value)
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    return ''


def _signature(node) -> str:
    if isinstance(node, ast.ClassDef):
        bases = [b for b in (_dotted(x) for x in node.bases) if b]
        return ', '.join(bases)
    a = node.args
    parts = [x.arg for x in a.posonlyargs + a.args]
    if a.vararg is not None:
        parts.append('*' + a.vararg.arg)
    elif a.kwonlyargs:
        parts.append('*')
    parts += [x.arg for x in a.kwonlyargs]
    if a.kwarg is not None:
        parts.append('**' + a.kwarg.arg)
    return ', '.join(parts)


def _docline(node) -> str:
    body = getattr(node, 'body', None)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str):
        for line in body[0].value.value.strip().splitlines():
            line = line.strip()
            if line:
                return line
    return ''


def _collect_units(tree, fid: int) -> list[Unit]:
    """Every def / async def / class; each unit owns the identifiers and strings of its own code
    (nested units own theirs; the outer unit keeps only the nested unit's name)."""
    units: list[Unit] = []
    # stack items: (node, unit or None, qual prefix)
    stack = [(tree, None, '')]
    Name, Attribute, Constant, Call = ast.Name, ast.Attribute, ast.Constant, ast.Call
    arg_t, keyword_t, alias_t = ast.arg, ast.keyword, ast.alias
    while stack:
        node, cur, prefix = stack.pop()
        if cur is None:
            # module level (or inside a non-unit block): only statements can hold units
            for fld in _STMT_FIELDS:
                block = getattr(node, fld, None)
                if not block:
                    continue
                for child in block:
                    kind = _DEF_KIND.get(type(child))
                    if kind is not None:
                        _open_unit(child, kind, fid, prefix, None, units, stack)
                    elif isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case)):
                        stack.append((child, None, prefix))
            continue
        for child in ast.iter_child_nodes(node):
            t = type(child)
            kind = _DEF_KIND.get(t)
            if kind is not None:
                cur.body.append(child.name)
                _open_unit(child, kind, fid, prefix, cur, units, stack)
                continue
            if t is Name:
                cur.body.append(child.id)
                continue
            if t is Constant:
                if isinstance(child.value, str):
                    cur.strings.append(child.value)
                continue
            if t is Attribute:
                cur.body.append(child.attr)
            elif t is Call:
                fn = child.func
                if type(fn) is Name:
                    cur.calls.add(fn.id)
                elif type(fn) is Attribute:
                    cur.calls.add(fn.attr)
            elif t is arg_t:
                cur.body.append(child.arg)
            elif t is keyword_t:
                if child.arg:
                    cur.body.append(child.arg)
            elif t is alias_t:
                cur.body.append(child.asname or child.name)
            stack.append((child, cur, prefix))
    return units


def _open_unit(node, kind, fid, prefix, parent, units, stack):
    qual = f'{prefix}.{node.name}' if prefix else node.name
    u = Unit(fid, node, kind, qual)
    u.sig = _signature(node)
    u.doc = _docline(node)
    units.append(u)
    # decorators, arguments, annotations, bases and body all belong to the new unit
    stack.append((node, u, qual))


class Index:
    def __init__(self, root: str):
        self.root = root
        self.files: list[str] = []
        self.file_comps: list[list[str]] = []
        self.file_module: list[list[str]] = []
        self.units: list[Unit] = []
        self.parse_failed: list[str] = []
        self.too_large: list[str] = []


def build_index(root: str, query_terms: set) -> Index:
    """Parses the repo and computes, per unit, its length and the tf of the query terms only."""
    idx = Index(root)
    for rel, path in iter_source_files(root):
        try:
            if os.path.getsize(path) > MAX_FILE_BYTES:
                idx.too_large.append(rel)
                continue
            with open(path, 'rb') as fh:
                src = fh.read()
            with warnings.catch_warnings():  # e.g. SyntaxWarning for invalid escapes: keep stderr clean
                warnings.simplefilter('ignore')
                tree = ast.parse(src)
        except (SyntaxError, ValueError, UnicodeDecodeError, RecursionError, MemoryError, OSError):
            idx.parse_failed.append(rel)
            continue
        fid = len(idx.files)
        idx.files.append(rel)
        comps = _comps(rel)
        idx.file_comps.append(comps)
        mod = module_comps(rel)
        idx.file_module.append(mod)
        mod_toks = tokenize(' '.join(mod))
        for u in _collect_units(tree, fid):
            ctx = mod_toks + tokenize(' '.join(u.qualname.split('.')[:-1]))
            name_toks = ident_tokens(u.name)
            body_toks: list[str] = []
            for ident in u.body:
                body_toks.extend(ident_tokens(ident))
            for s in u.strings:
                body_toks.extend(tokenize(s))
            u.dl = W_NAME * len(name_toks) + W_CONTEXT * len(ctx) + W_BODY * len(body_toks)
            tf: dict = {}
            for toks, w in ((name_toks, W_NAME), (ctx, W_CONTEXT), (body_toks, W_BODY)):
                for t in toks:
                    if t in query_terms:
                        tf[t] = tf.get(t, 0) + w
            u.tf = tf
            u.body = None
            u.strings = None
            idx.units.append(u)
    return idx


# ----------------------------------------------------------------------------- mentions
class Mentions:
    def __init__(self, query: str):
        self.simple: dict[str, int] = {}          # identifier -> first position
        self.dotted: dict[tuple, int] = {}         # lowercase components -> first position
        self.paths: dict[tuple, int] = {}          # path components -> first position
        self.frames: list[tuple] = []              # (path components, function name, position)
        self.raw: dict[str, int] = {}              # original-case identifier / dotted name -> position
        q = query
        for m in _FRAME_RE.finditer(q):
            self.frames.append((tuple(_comps(m.group(1))), m.group(3).split('.')[-1], m.start()))
        for m in _PATH_RE.finditer(q):
            comps = tuple(_comps(m.group(0)))
            if comps:
                self.paths.setdefault(comps, m.start())
        for m in _BACKTICK_RE.finditer(q):
            sm = _SPAN_NAME_RE.match(m.group(1).strip())
            if sm:
                name = sm.group(1)
                if '.' in name:
                    self._add_dotted(name, m.start())
                else:
                    self._add_simple(name, m.start())
        for m in _WORD_RE.finditer(q):
            tok = m.group(0)
            if (tok.strip('_') and '_' in tok) or any(c.isupper() for c in tok[1:]):
                self._add_simple(tok, m.start())
        for m in _DOTTED_RE.finditer(q):
            self._add_dotted(m.group(0), m.start())

    def _add_simple(self, tok, pos):
        if tok.startswith('__') and tok.endswith('__'):
            return  # dunder names (e.g. __init__) do not identify a unit
        if tok.lower() in DROP or len(tok) < 2:
            return
        if tok not in self.simple or pos < self.simple[tok]:
            self.simple[tok] = pos
        if tok not in self.raw or pos < self.raw[tok]:
            self.raw[tok] = pos

    def _add_dotted(self, d, pos):
        comps = tuple(c.lower() for c in d.split('.'))
        if comps[-1] == 'py' or len(comps) < 2:
            return
        if comps not in self.dotted or pos < self.dotted[comps]:
            self.dotted[comps] = pos
        if d not in self.raw or pos < self.raw[d]:
            self.raw[d] = pos


def _mention_positions(idx: Index, men: Mentions):
    """Earliest query position at which each unit / file is mentioned (None = not mentioned)."""
    nu = len(idx.units)
    name_pos = [None] * nu
    frame_pos = [None] * nu
    file_pos = [None] * len(idx.files)

    def upd(arr, i, p):
        if arr[i] is None or p < arr[i]:
            arr[i] = p

    by_name: dict[str, list[int]] = {}
    by_lname: dict[str, list[int]] = {}
    for i, u in enumerate(idx.units):
        by_name.setdefault(u.name, []).append(i)
        by_lname.setdefault(u.name.lower(), []).append(i)
    # simple identifiers: exact unit name
    for tok, p in men.simple.items():
        for i in by_name.get(tok, ()):
            upd(name_pos, i, p)
    # dotted names: suffix of module+qualname, or ends with a qualified (Class.method) qualname
    full_lower = {}
    for comps, p in men.dotted.items():
        n = len(comps)
        for i in by_lname.get(comps[-1], ()):
            u = idx.units[i]
            fl = full_lower.get(i)
            if fl is None:
                fl = tuple(c.lower() for c in idx.file_module[u.fid] + u.qualname.split('.'))
                full_lower[i] = fl
            ql = tuple(c.lower() for c in u.qualname.split('.'))
            if fl[-n:] == comps or (len(ql) >= 2 and comps[-len(ql):] == ql):
                upd(name_pos, i, p)
    # files: *.py paths, and dotted names whose first i>=2 components are a suffix of the module path
    by_base: dict[str, list[int]] = {}
    by_modlast: dict[str, list[int]] = {}
    mod_lower = []
    for fid, comps in enumerate(idx.file_comps):
        by_base.setdefault(comps[-1], []).append(fid)
        ml = tuple(c.lower() for c in idx.file_module[fid])
        mod_lower.append(ml)
        by_modlast.setdefault(ml[-1], []).append(fid)
    for comps, p in men.paths.items():
        for fid in by_base.get(comps[-1], ()):
            if path_matches(list(comps), idx.file_comps[fid]):
                upd(file_pos, fid, p)
    for comps, p in men.dotted.items():
        for i in range(2, len(comps) + 1):
            for fid in by_modlast.get(comps[i - 1], ()):
                ml = mod_lower[fid]
                if len(ml) >= i and ml[-i:] == comps[:i]:
                    upd(file_pos, fid, p)
    # traceback frames: same file and the frame's function name
    for fcomps, fname, p in men.frames:
        for i in by_name.get(fname, ()):
            if path_matches(list(fcomps), idx.file_comps[idx.units[i].fid]):
                upd(frame_pos, i, p)
    return name_pos, frame_pos, file_pos


# ----------------------------------------------------------------------------- scoring
def _bm25(idx: Index, qtoks: list[str]) -> list[float]:
    units = idx.units
    n = len(units)
    if n == 0:
        return []
    avgdl = sum(u.dl for u in units) / n or 1.0
    qcount: dict[str, int] = {}
    for t in qtoks:
        qcount[t] = qcount.get(t, 0) + 1
    df = {t: 0 for t in qcount}
    for u in units:
        for t in u.tf:
            df[t] += 1
    idf = {t: math.log(1.0 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}
    scores = []
    for u in units:
        s = 0.0
        if u.tf:
            norm = K1 * (1.0 - B + B * u.dl / avgdl)
            for t, f in u.tf.items():
                s += qcount[t] * idf[t] * f * (K1 + 1.0) / (f + norm)
        scores.append(s)
    return scores


def _call_graph(idx: Index):
    by_name: dict[str, list[int]] = {}
    for i, u in enumerate(idx.units):
        by_name.setdefault(u.name, []).append(i)
    callees = [set() for _ in idx.units]
    callers = [set() for _ in idx.units]
    for i, u in enumerate(idx.units):
        for name in u.calls:
            targets = by_name.get(name, ())
            if 0 < len(targets) <= MAX_CALL_TARGETS:
                for j in targets:
                    if j != i:
                        callees[i].add(j)
                        callers[j].add(i)
    return callers, callees


def localize(repo_root: str, query: str, graph: bool = False, max_functions: int = 200,
             extras: bool = False) -> dict:
    """Ranks units and files of `repo_root` for `query` (L1; with graph=True, L2)."""
    t0 = time.perf_counter()
    qtoks = tokenize(query)
    idx = build_index(repo_root, set(qtoks))
    men = Mentions(query)
    name_pos, frame_pos, file_pos = _mention_positions(idx, men)
    bm = _bm25(idx, qtoks)
    mx = max(bm) if bm else 0.0
    units = idx.units
    score = []
    for i, u in enumerate(units):
        s = (bm[i] / mx if mx > 0 else 0.0)
        s += BONUS_NAME * (name_pos[i] is not None)
        s += BONUS_FILE * (file_pos[u.fid] is not None)
        s += BONUS_FRAME * (frame_pos[i] is not None)
        score.append(s)
    callers, callees = _call_graph(idx)
    if graph:
        final = [s + GRAPH_WEIGHT * max((score[j] for j in callers[i] | callees[i]), default=0.0)
                 for i, s in enumerate(score)]
    else:
        final = score
    order = sorted(range(len(units)), key=lambda i: (-final[i], idx.files[units[i].fid], units[i].lineno))

    # files: max unit score + mention bonus; ties -> sum of the top-3 unit scores; then path
    per_file: list[list[float]] = [[] for _ in idx.files]
    for i, u in enumerate(units):
        per_file[u.fid].append(final[i])
    fkeys = []
    for fid, rel in enumerate(idx.files):
        ss = sorted(per_file[fid], reverse=True)
        top = ss[0] if ss else 0.0
        fs = top + FILE_MENTION_BONUS * (file_pos[fid] is not None)
        fkeys.append((-round(fs, 12), -round(sum(ss[:3]), 12), rel, fid, fs))
    fkeys.sort()

    def nb_names(js):
        js = sorted(js, key=lambda j: (-final[j], idx.files[units[j].fid], units[j].lineno))
        return [units[j].qualname for j in js[:4]]

    funcs = []
    for i in order[:max_functions]:
        u = units[i]
        funcs.append({'path': idx.files[u.fid], 'lineno': u.lineno, 'end_lineno': u.end_lineno,
                      'kind': u.kind, 'name': u.name, 'qualname': u.qualname, 'signature': u.sig,
                      'doc': u.doc, 'score': round(final[i], 6),
                      'callers': nb_names(callers[i]), 'callees': nb_names(callees[i])})
    files = [{'path': rel, 'score': round(fs, 6)} for _, _, rel, _, fs in fkeys]
    res = {'files': files, 'functions': funcs,
           'stats': {'files_indexed': len(idx.files), 'units': len(units),
                     'parse_failed': len(idx.parse_failed), 'too_large': len(idx.too_large),
                     'seconds': round(time.perf_counter() - t0, 4)}}
    if extras:
        res['parse_failed_files'] = list(idx.parse_failed)
        res['too_large_files'] = list(idx.too_large)
        res['mentions_only'] = _mentions_only(idx, name_pos, frame_pos, file_pos)
    return res


def _mentions_only(idx, name_pos, frame_pos, file_pos) -> dict:
    """Files and units literally named in the query, in order of first appearance."""
    units = idx.units
    upos = {}
    for i in range(len(units)):
        ps = [p for p in (name_pos[i], frame_pos[i]) if p is not None]
        if ps:
            upos[i] = min(ps)
    uorder = sorted(upos, key=lambda i: (upos[i], idx.files[units[i].fid], units[i].lineno))
    fpos = {fid: p for fid, p in enumerate(file_pos) if p is not None}
    for i, p in upos.items():
        fid = units[i].fid
        if fid not in fpos or p < fpos[fid]:
            fpos[fid] = p
    forder = sorted(fpos, key=lambda f: (fpos[f], idx.files[f]))
    return {'files': [idx.files[f] for f in forder],
            'functions': [{'path': idx.files[units[i].fid], 'lineno': units[i].lineno,
                           'end_lineno': units[i].end_lineno, 'kind': units[i].kind,
                           'qualname': units[i].qualname} for i in uorder]}


# ----------------------------------------------------------------------------- DEC3 entry point
def normalize_query(value) -> str:
    """One line of plain text from whatever arrived (a list repr is joined)."""
    q = (value or "").strip()
    if q[:1] in "[(":
        items = C._literal_list(q)
        if items:
            q = " ".join(items)
    q = q.strip().strip("'\"`").strip()
    return q


def _unit_line(f: dict) -> str:
    sig = f.get("signature") or ""
    if len(sig) > 80:
        sig = sig[:77] + "..."
    kind = f.get("kind")
    word = "class" if kind == "class" else ("async def" if kind == "async_function" else "def")
    head = f"{word} {f['qualname']}({sig})" if (sig or word != "class") else f"{word} {f['qualname']}"
    return f"   {head}   [lines {f['lineno']}-{f['end_lineno']}]"


def _line_count(root: str, rel: str) -> int:
    text = C.read_text_file(os.path.join(root, rel)) or ""
    return text.count("\n") + (0 if text.endswith("\n") or not text else 1)


def run(argv) -> str:
    root = C.find_repo_root()
    if not root:
        return "ERROR: no git repository found from PWD. Call again: " + C.CALL_LOCATE
    state = C.load_state(root)
    picks = [p for p in (state.get("picks") or []) if isinstance(p, str) and p]
    if picks:
        return f"ALREADY PICKED. Reply exactly: {C.files_line(picks)}"
    query = normalize_query(C.one_value(C.parse_args(argv), "query"))
    if not query:
        return "ERROR: the query is empty. Call exactly: " + C.CALL_LOCATE
    res = localize(root, query, graph=False, max_functions=200)
    files = res.get("files") or []
    funcs = res.get("functions") or []
    men = Mentions(query)
    mentions = [name for name, _ in sorted(men.raw.items(), key=lambda kv: (kv[1], kv[0]))]
    state["query"] = query[:4000]
    state["mentions"] = mentions[:100]
    if not files or not any(f.get("score", 0) > 0 for f in files):
        C.save_state(root, state)
        return ("No source file matched the query words. Call locate.py again with names from the "
                "issue, or name the file yourself: " + C.CALL_PICK)
    tail = "Next: " + C.CALL_PICK
    lines = ["Candidate files (pick at most 2):"]
    used = len(lines[0]) + 1 + len(tail) + 1
    shown: list[str] = []
    for f in [f for f in files if f.get("score", 0) > 0][:TOP_FILES]:  # no zero-score filler
        rel = f["path"]
        block = [f"{len(shown) + 1}. {rel} ({_line_count(root, rel)} lines)"]
        seen_q: set = set()
        for u in funcs:
            if u["path"] != rel or u["qualname"] in seen_q:
                continue  # typing overloads share a qualname: list the best one only
            seen_q.add(u["qualname"])
            block.append(_unit_line(u))
            if len(seen_q) >= UNITS_PER_FILE:
                break
        text = "\n".join(block)
        if used + len(text) + 1 > OUT_CAP:
            if shown:
                break
            text = text[: max(0, OUT_CAP - used - 1)]
        lines.append(text)
        used += len(text) + 1
        shown.append(rel)
    lines.append(tail)
    state["candidates"] = shown
    state["units"] = [
        {"path": u["path"], "qualname": u["qualname"], "name": u["name"], "kind": u["kind"],
         "lineno": u["lineno"], "end_lineno": u["end_lineno"]}
        for u in funcs[:STATE_UNITS]
    ]
    C.save_state(root, state)
    return "\n".join(lines)


def main(argv=None) -> int:
    argv = sys.argv if argv is None else argv
    try:
        out = run(argv)
    except Exception as exc:  # noqa: BLE001 - never raise out of a skill script
        out = f"ERROR: locate.py failed ({type(exc).__name__}: {str(exc)[:200]}). Call again: " + C.CALL_LOCATE
    C.report(out, OUT_CAP)
    return 0


if __name__ == "__main__":
    main()
