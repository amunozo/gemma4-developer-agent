# Gemma 4 Developer Agent — Small-Model (E4B) Staged Pipeline

Final submissions for the Kaggle competition [**Google — The Gemma 4 Developer Agent**](https://www.kaggle.com/competitions/gemma-4-developer-agent), targeting the **$10,000 Small-Model Bonus Prize** (Gemma 4 E2B / E4B).

- **Model:** `gemma-4-e4b-it-qat-w4a16-ct` (4-bit QAT, no LoRA adapters — pure YAML/Markdown/Python Google ADK agent)
- **Live leaderboard:** **rank 1 of 1,765 small-model teams**, tied at `0.12` (7 of 58 tasks solved; organizers' snapshot of 2026-12-01). The live leaderboard (Kaggle calls it "public") is scored on one hidden set of 58 tasks while the competition runs.
- **Final ranking:** `0.06` and `0.05` (4 and 3 of 58 tasks) for the two selected entries. The final ranking (Kaggle's "private" leaderboard) uses a second hidden set of 58 tasks that is only revealed after the deadline.
- **How to read the gap:** the same S13 zip scored 4, 5 and 4 tasks across three reads of the final set and 7, 4 and 5 across three reads of the live set, so the live rank 1 was largely one lucky read. The official small-model prize ranking has not been published yet.

---

## Architecture

Open-ended single-agent loops on Gemma 4 E4B scored `0.03–0.05` on the live leaderboard (exhausting tool budgets on aimless exploration or leaking malformed tool calls). Replacing the open loop with a deterministic four-stage Google ADK pipeline (`+Loc` harness decomposition, building on Dente et al., AgenticDev '26) lifted E4B's best live-leaderboard reads to **`0.10–0.12`** and roughly doubled its average solve rate on both hidden sets (numbers under *What Worked*):

```
SequentialAgent (swe_dec3)
 ├── 1. locator_agent   (include_contents: none)
 │      └─ dec3/locate.py (ranks candidate files) -> dec3/pick.py (saves <= 2 files)
 ├── 2. repair_loop     (LoopAgent, max_iterations: 3)
 │      ├─ patcher_agent (include_contents: none)
 │      │   └─ dec3/show.py (bounded code view + signatures) -> edit_file
 │      └─ checker_agent (include_contents: none)
 │          └─ dec3/check.py (compile + import [+ stem test gate in S27]) -> submit_patch
 └── 3. finisher_agent  (include_contents: none)
        └─ dec3/finish.py (fallback check) -> submit_patch
```

Every stage runs with `include_contents: none` and communicates through a state file inside the repository (`.git/dec3/state.json`), eliminating context drift and compaction loops under the 32,768-token window and the 5-minute / 32-call per-task budget set in `eval_config.yaml`.

---

## Final Submissions

Kaggle ranks each team by the better of up to **2 selected final submissions** on the final task set and breaks ties by **earliest submission timestamp** (Official Rules, Section 7). We selected a barbell pair:

| Directory | Kaggle # | Uploaded (UTC) | Live leaderboard | Final ranking | What it is |
|---|---|---|---|---|---|
| [`submissions/s13_dec3_e4b/`](submissions/s13_dec3_e4b/) | **S13** (`DEC3_e4b`) | `2026-11-05 15:39` | **`0.12`** (7/58) | `0.06` (4/58) | Original staged pipeline (`locate → patch → check → finish`). Zero dev-set tuning, no test gate, and a 25-day tiebreaker advantage. Pooled across 3 unchanged uploads: `16/174 (9.2%)` live, `13/174 (7.5%)` final. |
| [`submissions/s27_dec3swg2pn_e4b/`](submissions/s27_dec3swg2pn_e4b/) | **S27** (`DEC3SWG2PN_e4b`) | `2026-11-30 19:13` | **`0.10`** (6/58) | `0.05` (3/58) | S13 + prose locator + upgraded `show.py` (callee signatures, protected whole first pick, whole long units up to 14k chars) + `compare_places` patcher prompt + narrow exact-stem (`test_<stem>.py`) existing-test gate. |

---

## Key Empirical Findings

Every change was gated by paired local repeats on the 103-task competition dev set (within sequential 300 s caps) and audited offline on a 118-task / 100-unseen-repo external holdout (**H150**, 655 real E4B patches).

### What Worked
1. **Staged harness decomposition (`DEC3_e4b`):** Roughly doubled E4B's solve rate on both hidden sets. Live leaderboard: 17/406 (`4.2%`) over the 7 earlier non-staged entries → 72/812 (`8.9%`) over the 14 valid staged entries. Final ranking, same entries: 15/406 (`3.7%`) → 54/812 (`6.7%`).
2. **Prose tool instructions (`prompts/locator.md` in S27):** Showing Python-syntax tool examples like `run_skill_script(file_path="...")` caused Gemma 4 E4B to emit `<|tool_call>call:run_skill_script(...)<tool_call|>` with parentheses instead of Gemma's brace syntax, silently dropping the turn. Rewriting tool instructions in plain prose eliminated locator tool-call leaks (`18 → 0 / 206` sessions).
3. **Upgraded code view (`skills/dec3/scripts/show.py` in S27):** Adding bounded cross-file callee signatures (`<= 1,500` chars), protecting the whole first pick in two-file views, and printing top-ranked long functions whole up to 14k chars increased full gold-line visibility on H150's 100 unseen repos (`349 → 364 / 671` sessions, `+18 / −3`, `0` script errors, max `11,129` tokens vs `32,768` cap).
4. **Unseen-repo audit of the existing-test gate (`skills/dec3/scripts/check.py` in S27):** A generalized import/symbol fallback test gate boosted in-sample 103-task scores (`76/390 = 19.5%` vs `15.5%` baseline), but replaying it on H150's 100 unseen repos exposed severe overfitting (`15.3%` gold false-RETRY, `4.1%` right-patch false-RETRY, 2× check latency). Restricting the gate to exact `test_<stem>.py` matches (`GATE_FALLBACK = False`) cut right-patch false-RETRY to **`0/147`** while still catching **`65/508`** wrong patches (`2.3 s` median overhead, guarded by `>= 120 s` remaining).

### What Didn't Work (Ruled Out Under Frozen Paired Bars)
- **PEFT LoRA & distillation (5+ adapters):** 31B→E4B trajectory distillation, repair LoRAs, and per-stage patcher/locator LoRAs produced `0` verified end-to-end gains and added ~20–26% vLLM decode slowdown.
- **Thought-length / weight editing:** Turning off thinking, capping thinking tokens, or steering thought-end logits left E4B reasoning in plain text or skipping tool calls.
- **Multi-attempt patch voting & pairwise LLM patch judges:** Consensus voting over 3 attempts lost within the sequential time cap (`−3/206`); an enclosing-context pairwise judge scored `0.621` pair accuracy (below `0.645` blind diff and `< 0.70` bar).
- **Prompt-only "verify first" rules & extra call/time budgets:** E4B rationalized broken patches and submitted anyway.

---

## Quickstart

Requires Python 3.10+, `git`, `pyyaml`, and `pytest`:

```bash
pip install -r requirements.txt

# 1. Validate both final submissions (YAML + !include refs + Python syntax + no .pyc)
PYTHONDONTWRITEBYTECODE=1 python3 scripts/validate.py

# 2. Run the self-contained unit test suite (synthetic git repos, no GPU or dataset needed)
PYTHONDONTWRITEBYTECODE=1 python3 -m pytest tests/test_submissions.py -q -p no:cacheprovider

# 3. Package either submission into a Kaggle-ready zip
python3 scripts/package.py submissions/s13_dec3_e4b dist/s13_submission.zip
python3 scripts/package.py submissions/s27_dec3swg2pn_e4b dist/s27_submission.zip
```

---

## Attribution & License

Released under the [MIT License](LICENSE).

Shared helper logic in `skills/dec3/scripts/common.py` and the `+Loc` pipeline shape descend from the MIT-licensed artifact accompanying *"Who Should Own the Loop? Harness Decomposition for Small-Model Repository Repair"* (AgenticDev '26, DOI `10.1145/3843282.3844442`); its MIT notice is preserved in each submission's `skills/dec3/LICENSE-MIT.txt`.
