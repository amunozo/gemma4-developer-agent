---
name: dec3
description: Scripts of the staged repair pipeline. Rank candidate files for an issue, save the chosen ones, show their code, check the edits, finish. Call them directly; nothing needs to be loaded first.
---

# dec3

No skill needs to be loaded. Run each script with the tool run_skill_script, skill_name dec3, and one of these file_path values:

- scripts/locate.py with args {"query": "<the issue title and the names it mentions>"}: ranks candidate files for the issue (locator, first call).
- scripts/pick.py with args {"files": "<path/one.py>,<path/two.py>"}: saves the chosen file or files, one or two paths separated by a comma (locator, second call).
- scripts/show.py, no args: shows the current code of the saved files (patcher, first call of every round).
- scripts/check.py, no args: compiles and imports the changed files, restores broken ones, prints `SUBMIT NOW` or `RETRY: <reason>` on its first line (checker).
- scripts/finish.py, no args: keeps only the compiling edits before the final submit (finisher).

Decide only from the first line of check.py's output: `SUBMIT NOW` means use the tool submit_patch; `RETRY:` means another edit round.
