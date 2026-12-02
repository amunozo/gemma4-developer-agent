#!/usr/bin/env python3
"""Package a submission directory into a Kaggle-ready submission.zip."""
from __future__ import annotations

import hashlib
import sys
import zipfile
from pathlib import Path


def package_submission(sub_dir: Path, out_zip: Path) -> tuple[int, str]:
    sub_dir = sub_dir.resolve()
    if not (sub_dir / "agent.yaml").is_file():
        raise FileNotFoundError(f"agent.yaml not found in {sub_dir}")
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    files = sorted(
        p for p in sub_dir.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in {".pyc", ".pyo"}
    )
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.write(f, f.relative_to(sub_dir).as_posix())
    sha = hashlib.sha256(out_zip.read_bytes()).hexdigest()
    return len(files), sha


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not (1 <= len(args) <= 2):
        print("Usage: python3 scripts/package.py <submission_dir> [output.zip]", file=sys.stderr)
        return 2
    sub_dir = Path(args[0])
    out_zip = Path(args[1]) if len(args) == 2 else Path(f"{sub_dir.name}.zip")
    count, sha = package_submission(sub_dir, out_zip)
    print(f"Wrote {out_zip} ({count} files, sha256={sha[:12]}...)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
