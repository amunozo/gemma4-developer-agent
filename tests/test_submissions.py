"""Self-contained unit tests for the final Gemma 4 E4B submissions (S13 and S27).

Run without any external dataset or GPU:
    PYTHONDONTWRITEBYTECODE=1 python3 -m pytest tests/test_submissions.py -q -p no:cacheprovider
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[1]
SUBMISSIONS = {
    "s13_dec3_e4b": REPO_ROOT / "submissions" / "s13_dec3_e4b",
    "s27_dec3swg2pn_e4b": REPO_ROOT / "submissions" / "s27_dec3swg2pn_e4b",
}

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import package as pkg_mod  # noqa: E402
import validate as val_mod  # noqa: E402


def _load_script(sub_name: str, script_name: str):
    scripts_dir = SUBMISSIONS[sub_name] / "skills" / "dec3" / "scripts"
    spec = importlib.util.spec_from_file_location(
        f"{sub_name}_{script_name}_{time.time_ns()}",
        scripts_dir / f"{script_name}.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=test", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _make_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    r = tmp_path / "repo"
    for rel, txt in files.items():
        p = r / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")
    _git(r, "init", "-q")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "base")
    _git(r, "tag", "-f", "_swegemma_baseline")
    return r


def test_validate_both_submissions():
    for name, sub_dir in SUBMISSIONS.items():
        errs = val_mod.validate_submission(sub_dir)
        assert errs == [], f"{name} validation errors: {errs}"


def test_package_zip_roundtrip(tmp_path: Path):
    for name, sub_dir in SUBMISSIONS.items():
        out_zip = tmp_path / f"{name}.zip"
        count, sha = pkg_mod.package_submission(sub_dir, out_zip)
        assert count > 10
        assert len(sha) == 64
        with zipfile.ZipFile(out_zip) as zf:
            names = zf.namelist()
            assert "agent.yaml" in names
            assert "eval_config.yaml" in names
            assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)


@pytest.mark.parametrize("sub_name", list(SUBMISSIONS))
def test_end_to_end_pipeline_both_submissions(sub_name: str, tmp_path: Path, monkeypatch, capsys):
    r = _make_repo(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/calc.py": "def add_numbers(a, b):\n    return a - b\n",
            "tests/test_calc.py": (
                "from pkg.calc import add_numbers\n\n"
                "def test_add_numbers():\n    assert add_numbers(2, 3) == 5\n"
            ),
        },
    )
    monkeypatch.setenv("PWD", str(r))
    monkeypatch.chdir(r)

    locate = _load_script(sub_name, "locate")
    pick = _load_script(sub_name, "pick")
    show = _load_script(sub_name, "show")
    check = _load_script(sub_name, "check")
    finish = _load_script(sub_name, "finish")

    loc_out = locate.run(["locate.py", "--query", "add_numbers"])
    assert "pkg/calc.py" in loc_out

    pick_out = pick.run(["pick.py", "--files", "pkg/calc.py"])
    assert "pkg/calc.py" in pick_out

    show_out, show_cap = show.run(["show.py"])
    assert len(show_out) <= show_cap
    assert "def add_numbers" in show_out
    assert "Round 1 of 3" in show_out

    # Apply the fix and verify check.py approves submission
    (r / "pkg/calc.py").write_text("def add_numbers(a, b):\n    return a + b\n", encoding="utf-8")
    check_line, _ = check.evaluate(str(r), False)
    assert check_line.startswith("SUBMIT NOW"), check_line

    assert finish.main() == 0
    fin_out = capsys.readouterr().out
    assert "SUBMIT NOW" in fin_out, fin_out


def test_s27_prose_locator_no_literal_calls():
    txt = (SUBMISSIONS["s27_dec3swg2pn_e4b"] / "prompts" / "locator.md").read_text(encoding="utf-8")
    assert "run_skill_script(" not in txt
    assert 'file_path="' not in txt
    assert "scripts/locate.py" in txt and "scripts/pick.py" in txt


def test_s27_narrow_stem_gate_behavior(tmp_path: Path, monkeypatch):
    conftest_writes = (
        "import pathlib\n"
        "pathlib.Path(__file__).parent.parent.joinpath('pkg', 'made_by_tests.txt').write_text('x')\n"
    )
    r = _make_repo(
        tmp_path,
        {
            "pyproject.toml": '[tool.pytest.ini_options]\nfilterwarnings = ["error"]\n',
            "pkg/__init__.py": "",
            "pkg/calc.py": (
                "import warnings\n\n"
                "def add(a, b):\n"
                "    warnings.warn('legacy', DeprecationWarning)\n"
                "    return a + b\n"
            ),
            "pkg/other.py": "def mul(a, b):\n    return a * b\n",
            "docs_src/tut/tut01.py": "VAL = 1\n",
            "tests/conftest.py": conftest_writes,
            "tests/test_calc.py": (
                "from pkg.calc import add\n\n"
                "def test_add():\n    assert add(1, 2) == 3\n"
            ),
            # Non-stem test file importing pkg.other — must NOT run when GATE_FALLBACK is False
            "tests/test_unrelated_name.py": (
                "from pkg.other import mul\n\n"
                "def test_mul():\n    assert mul(2, 3) == 6\n"
            ),
            "tests/test_tut01.py": (
                "from docs_src.tut.tut01 import VAL\n\n"
                "def test_val():\n    assert VAL == 1\n"
            ),
        },
    )
    monkeypatch.setenv("PWD", str(r))
    monkeypatch.chdir(r)

    chk = _load_script("s27_dec3swg2pn_e4b", "check")
    assert chk.GATE_FALLBACK is False
    # docs_src skipped; non-stem test file not selected
    assert chk.gate_test_files(str(r), ["docs_src/tut/tut01.py"], {}) == []
    assert chk.gate_test_files(str(r), ["pkg/other.py"], {}) == []
    assert chk.gate_test_files(str(r), ["pkg/calc.py"], {}) == ["tests/test_calc.py"]

    breaking = (
        "import warnings\n\n"
        "def add(a, b):\n"
        "    warnings.warn('legacy', DeprecationWarning)\n"
        "    return a + b + 1\n"
    )
    harmless = (
        "import warnings\n\n"
        "def add(a, b):\n"
        "    warnings.warn('legacy', DeprecationWarning)\n"
        "    return b + a\n"
    )

    # 1. Time guard on scorer root: skipped when < 120s left
    (r / "pkg/calc.py").write_text(breaking, encoding="utf-8")
    chk_low = _load_script("s27_dec3swg2pn_e4b", "check")
    monkeypatch.setattr(chk_low, "SCORER_ROOT", str(r))
    monkeypatch.setattr(chk_low.C, "remaining_seconds", lambda root: 100.0)
    line_low, _ = chk_low.evaluate(str(r), False)
    assert not line_low.startswith("RETRY"), line_low
    assert (r / "pkg/calc.py").read_text(encoding="utf-8") == breaking

    # Reset state for fresh session test
    chk_low.C.save_state(str(r), {})

    # 2. Breaking edit triggers RETRY, restores file, cleans conftest litter, and runs once per session
    chk_ok = _load_script("s27_dec3swg2pn_e4b", "check")
    monkeypatch.setattr(chk_ok, "SCORER_ROOT", str(r))
    monkeypatch.setattr(chk_ok.C, "remaining_seconds", lambda root: 200.0)
    line1, _ = chk_ok.evaluate(str(r), False)
    assert line1.startswith("RETRY") and "breaks 1 existing test" in line1, line1
    assert (r / "pkg/calc.py").read_text(encoding="utf-8") != breaking
    assert not (r / "pkg/made_by_tests.txt").exists()

    # Second round is not gated again
    (r / "pkg/calc.py").write_text(breaking, encoding="utf-8")
    line2, _ = chk_ok.evaluate(str(r), False)
    assert "existing test" not in line2, line2

    # 3. Harmless edit passes and leaves git tree clean of test litter
    chk_ok.C.save_state(str(r), {})
    (r / "pkg/calc.py").write_text(harmless, encoding="utf-8")
    chk_pass = _load_script("s27_dec3swg2pn_e4b", "check")
    line3, _ = chk_pass.evaluate(str(r), False)
    assert line3.startswith("SUBMIT NOW"), line3
    assert not (r / "pkg/made_by_tests.txt").exists()


def test_s27_show_upgrades(tmp_path: Path, monkeypatch):
    # 1. Bounded signature block on huge modules
    big_dir = tmp_path / "big_sig"
    filler = "\n".join(f"X{i} = [{i}, {i}, {i}]" for i in range(18000))
    files = {"pkg/__init__.py": ""}
    calls = []
    for k in range(10):
        files[f"pkg/mod{k}.py"] = f"def helper_fn_{k}(alpha, beta=1, *, gamma=None):\n    return alpha\n\n{filler}\n"
        calls.append(f"    helper_fn_{k}(1, 2)")
    files["pkg/main.py"] = "def entry():\n" + "\n".join(calls) + "\n"
    r_big = _make_repo(big_dir, files)
    show = _load_script("s27_dec3swg2pn_e4b", "show")
    lines = (r_big / "pkg/main.py").read_text(encoding="utf-8").split("\n")
    t0 = time.time()
    block = show.signature_block(str(r_big), {"query": ""}, [("pkg/main.py", lines)], "\n".join(lines))
    assert time.time() - t0 < 12
    assert len(block) <= show.SIG_MAX
    assert "helper_fn_0(alpha, beta=1, *, gamma=None)" in block

    # 2. Protected whole first pick with signatures + whole 9k ranked function
    body_a = "from pkg.ext import external_helper\n\n" + "".join(
        f"def func_{k:03d}(x):\n    return external_helper(x, {k}, flag=True)\n\n" for k in range(280)
    )
    long_fn = (
        "def big_target_fn(val):\n"
        + "".join(f"    val += {i}  # padding line {i:04d}\n" for i in range(260))
        + "    return val\n"
    )
    body_b = "def small_a():\n    return 1\n\n" + long_fn + "\ndef small_b():\n    return 2\n"
    body_c = "def external_helper(x: int, k: int, flag: bool = False) -> int:\n    return x + k\n"
    huge_extra = "\n".join(f"def pad_{k:03d}():\n    return {k}\n" for k in range(1100))

    r_view = _make_repo(
        tmp_path / "view",
        {
            "pkg/__init__.py": "",
            "pkg/a.py": body_a,
            "pkg/b.py": body_b,
            "pkg/ext.py": body_c,
            "pkg/huge.py": long_fn + "\n" + huge_extra,
        },
    )
    monkeypatch.setenv("PWD", str(r_view))
    monkeypatch.chdir(r_view)
    show2 = _load_script("s27_dec3swg2pn_e4b", "show")
    show2.C.save_state(str(r_view), {"picks": ["pkg/a.py", "pkg/b.py"], "query": "big_target_fn"})
    out, cap = show2.run(["show.py"])
    assert cap == show2.SPLIT_CAP
    assert len(out) <= cap
    assert "=== pkg/a.py (" in out and "whole file)" in out
    assert "Round 1 of 3" in out

    show2.C._TRACKED_CACHE.clear()
    show2.C.save_state(str(r_view), {"picks": ["pkg/huge.py"], "mentions": ["big_target_fn"]})
    out2, cap2 = show2.run(["show.py"])
    assert len(out2) <= cap2
    assert "def big_target_fn" in out2
    assert "lines omitted (read_file" not in out2
    assert "# padding line 0130" in out2
