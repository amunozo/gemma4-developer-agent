"""dec3/finish.py: the final check before the last submit (finisher).

    run_skill_script(skill_name="dec3", file_path="scripts/finish.py")

Design section 3.6: ``check.main(final=True)``. It takes no arguments (any are ignored), so the
finisher cannot get the shape wrong. Broken edits are restored, whatever compiles is kept, and the
first line is always ``SUBMIT NOW: ...``. Never raises; always exits 0.
"""
from __future__ import annotations

import importlib.util
import os
import sys

sys.dont_write_bytecode = True

_HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    try:
        spec = importlib.util.spec_from_file_location("dec3_skill_check", os.path.join(_HERE, "check.py"))
        check = importlib.util.module_from_spec(spec)
        sys.modules["dec3_skill_check"] = check
        spec.loader.exec_module(check)
        return check.main(final=True)
    except Exception as exc:  # noqa: BLE001 - never raise out of a skill script
        sys.stdout.write(f"SUBMIT NOW: the final check failed ({type(exc).__name__}: {str(exc)[:160]}). "
                         "Submit anyway.\n")
        sys.stdout.flush()
        return 0


if __name__ == "__main__":
    main()
