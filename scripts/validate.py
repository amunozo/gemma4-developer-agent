#!/usr/bin/env python3
"""Offline validator for Gemma 4 Developer Agent ADK submissions.

Checks YAML syntax (including !include tags), referenced prompts/configs/sub-agents/skills,
Python syntax for every skill script (without leaving .pyc files behind), and absence of
disallowed __pycache__ / .pyc artifacts.
"""
from __future__ import annotations

import py_compile
import sys
import tempfile
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUBMISSIONS = [
    REPO_ROOT / "submissions" / "s13_dec3_e4b",
    REPO_ROOT / "submissions" / "s27_dec3swg2pn_e4b",
]


def _load_yaml_with_includes(path: Path, root: Path, errors: list[str]) -> object:
    class IncludeLoader(yaml.SafeLoader):
        pass

    def _construct_include(loader: yaml.SafeLoader, node: yaml.Node) -> object:
        rel = loader.construct_scalar(node)
        target = (path.parent / rel).resolve()
        if not target.is_file():
            errors.append(f"{path.relative_to(root)}: missing !include target {rel!r}")
            return None
        try:
            target.relative_to(root.resolve())
        except ValueError:
            errors.append(f"{path.relative_to(root)}: !include escapes submission dir: {rel!r}")
            return None
        if target.suffix in {".yaml", ".yml"}:
            return _load_yaml_with_includes(target, root, errors)
        return target.read_text(encoding="utf-8")

    IncludeLoader.add_constructor("!include", _construct_include)
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=IncludeLoader)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{path.relative_to(root)}: YAML parse error: {exc}")
        return None


def validate_submission(sub_dir: Path) -> list[str]:
    errors: list[str] = []
    sub_dir = sub_dir.resolve()
    if not sub_dir.is_dir():
        return [f"not a directory: {sub_dir}"]

    for req in ("agent.yaml", "eval_config.yaml"):
        if not (sub_dir / req).is_file():
            errors.append(f"missing required file: {req}")

    # Disallowed bytecode artifacts (rejected by Kaggle's submission validator)
    for bad in sub_dir.rglob("*"):
        if bad.name == "__pycache__" or bad.suffix in {".pyc", ".pyo"}:
            errors.append(f"disallowed bytecode artifact: {bad.relative_to(sub_dir)}")

    # Parse every YAML file and validate sub_agents / skills references
    yaml_files = sorted(list(sub_dir.rglob("*.yaml")) + list(sub_dir.rglob("*.yml")))
    for yf in yaml_files:
        data = _load_yaml_with_includes(yf, sub_dir, errors)
        if not isinstance(data, dict):
            continue
        for entry in data.get("sub_agents") or []:
            if isinstance(entry, dict) and "config_path" in entry:
                ref = (yf.parent / entry["config_path"]).resolve()
                if not ref.is_file():
                    errors.append(
                        f"{yf.relative_to(sub_dir)}: missing sub_agent {entry['config_path']!r}"
                    )
        for skill in data.get("skills") or []:
            if isinstance(skill, str):
                skill_dir = (sub_dir / skill).resolve()
                if not (skill_dir / "SKILL.md").is_file():
                    errors.append(f"{yf.relative_to(sub_dir)}: missing skill {skill!r} (no SKILL.md)")

    # Compile all Python skill scripts into a temporary directory
    py_files = sorted((sub_dir / "skills").rglob("*.py")) if (sub_dir / "skills").is_dir() else []
    with tempfile.TemporaryDirectory() as tmp:
        for i, pf in enumerate(py_files):
            try:
                py_compile.compile(str(pf), cfile=str(Path(tmp) / f"s{i}.pyc"), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"{pf.relative_to(sub_dir)}: syntax error: {exc}")

    return errors


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    targets = [Path(a) for a in args] if args else DEFAULT_SUBMISSIONS
    failed = False
    for sub in targets:
        errs = validate_submission(sub)
        if errs:
            failed = True
            print(f"FAIL {sub}:")
            for e in errs:
                print(f"  - {e}")
        else:
            n_files = sum(1 for p in sub.rglob("*") if p.is_file())
            print(f"OK   {sub.name} ({n_files} files)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
