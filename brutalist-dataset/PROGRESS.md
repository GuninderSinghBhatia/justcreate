# JUSTCREATE brutalist dataset: progress log

Project: `E:\projects\justcreate\brutalist-dataset` (branch `feat/brutalist-dataset`, nothing committed yet).
Source of truth: `justcreate-brutalist-code-model-plan.md`. Rules: private only, polite crawling, resumable,
no secrets in code, pilot before scale, only do what is asked.

Last updated 2026-12-15T13:28:33+00:00

## Current release

V2 is in data/v2. The original 89-site dataset and evaluation pilot are unchanged.
609 sites reassessed. 447 retained (80 previous passes, 279 from review, 88 from rejections).
37 retained mobile repairs. See audit.jsonl, summary.json and review.html. Edge layout and CLIP
screening were augmented by inspection of 136 borderline pairs, recovering 64. Local Qwen generated
new briefs, with scanner-based style tags and targeted corrections. No synthetic sites.
439 training sites / 1317 rows. Validation and test each retain four original sites / 12 rows.
8192 context retains 1317 training rows, 6144 retains 1169, 4096 retains 823, 3072 retains 571.
Upload only JustCreate_V2_Kaggle.ipynb privately. Notebook validated locally with real tokenizer and
simulated retries. Kaggle GPU training has not run. Compare against the original held-out prompts.
The existing evaluation scripts still use V1 training references. Switch reference paths and
recompute repaired-page embeddings before using their memorisation metrics for V2.

## V1 history

Stage 11 harness implemented. Local pilot of 10 distinct prompts, 40 outputs across settings and seeds.
See EVALUATION.md and data/eval/index.html. Full 48-prompt run, human scoring, production comparison
and tuned checkpoint evaluation remain outstanding. No production changes.

Stages 7, 8 and 10 completed for the 89 passed sites. Stage 9 skipped by user request.
267 distinct Sol briefs with six sub-styles and 13 purposes. No synthetic sites.
data/briefs.jsonl contains labels, scanner features and evidence. Run python -m src.assemble to rebuild splits.
data/final contains 243 train, 12 validation and 12 test rows. All 89 sites are disjoint across splits.
Verified IDs, content, site coverage and local package data/justcreate-brutalist-real.zip.

Stages 5 and 6 complete. All 609 eligible pages have HTML, desktop and mobile PNGs,
and both OpenCLIP scores. Exclude switchbladegrassland.121.lt from the 610 archived files.
89 pass, 344 manual review, 176 rejected, zero processing errors. See data/review.html,
data/similarity_all.jsonl and data/gate_*.jsonl. Reject reasons overlap (106 token cap,
81 mobile overflow, 4 blank desktop and 3 blank mobile).
Stage 7 duplicate checks found 609 structures and one pair above 0.97 on both screens,
sgustokstudio.com and rotato.party. Both already rejected. No files removed.
User explicitly skipped stage 9. Use only collected sites. No active model workers.

## How to check progress

```powershell
cd E:\projects\justcreate\brutalist-dataset
.venv\Scripts\python -c "from src.common import State; print(State().counts('normalise'))"
(Get-ChildItem data\tierB).Count
```

## Done

| Stage | Result |
|---|---|
| 1 Index scraper (`src/index_scraper.py`) | 1,599 entries -> 1,562 unique sites; thumbnails 1,561; detail pages 903 |
| 2 Fetch (`src/fetch_site.py`) | ok 968, dead 397, blocked 142 (100 robots.txt), timeout 49, error 6. Data in `data/raw/` |
| 3 Clean, Tier A (`src/clean.py`) | 613 kept (cap raised 60 KB -> 120 KB with user approval). `data/tierA/`, drop report `data/tierA_report.jsonl` |
| 4 Scanner (`src/scanner.py`) | Rule-based brutalism score + soft-UI tells. Tests on 3 brutalist + 3 polished fixtures. All 613 scanned: p10/p50/p90 = 44/62/75. `data/scan_tierA.jsonl` |
| 5 Normaliser (`src/normalise.py`) | Sonnet pilot: 20 pages, median 2.8k output tokens, all ok. 32 pages done on Sonnet before switching to DeepSeek (user's call; no Claude API key). DeepSeek test page 56.digital ok |

Tests: 60 passing (`.venv\Scripts\python -m pytest -q`).

## Decisions and deviations (reported to the user)

- No Claude API key: Sonnet ran through the Claude Code CLI on the user's Pro plan, not the paid API.
- DeepSeek replaced Sonnet for stage 5 at the user's request. The plan names Sonnet: this is a deviation.
  Pages go to opencode's free service; its data terms were not checked.
- opencode's free model only serves opencode's built-in agent, so the rewrite rules go in the message
  (page sent on stdin) and the agent runs with `--auto` (permissions auto-approved, user's request).
- The 32 Sonnet rewrites are kept; each report row records which model wrote it.
- Plan vs prompt conflicts: HF push (ask at stage 12), Board/Prompt toggle (include in stage 13),
  extra scanner features (done), Firecrawl fallback for blocked sites (not used).

## Next

Colab training stub remains separate. Do not include unreviewed pages.
Keep data private. Stage 13 UI only when requested.

## Log

- 20:28 UTC: 348 saved, 262 pending. Switched to rolling workers. Check data/sol_fast.out and data/sol_fast.err. Do not launch duplicate runners.

- 18:56 UTC: Claude Pro session limit hit; run stopped via the 5-errors rule. 233 ok, 380 left. API-equivalent total $12.26.

- 18:54 UTC: Sonnet run: 51 pages, no failures, about 6 per min. 215 ok total, 398 left, ETA about 1 h. API-equivalent total $9.99.

- 18:50 UTC: Sonnet run going: 19 pages so far, no failures. 183 ok total, 430 left. API-equivalent total $5.93.

- 18:47 UTC: User switched the rest to Sonnet (no more ChatGPT usage). Sonnet run started, 3 workers, 449 left.

- 18:42 UTC: Sol run stopped by the user. 164 ok total, 449 left. Resume with the same command.

- 18:41 UTC: Sol run going: 42 pages in 12 min (about 3.5 per min), no failures. 162 ok total, 451 left. ETA about 2 h.

- 18:29 UTC: Switched to gpt-6.2-sol (user approved after the 5-page test). Luna run stopped at 120 ok. Sol run started, 6 workers, 493 left.

- 18:27 UTC: Sol vs Luna test on 5 pages (`data/compare_sol/compare.png`). Sol is visibly more faithful (keeps list rows and image grids that Luna dropped), about 1.5-2x slower and larger. Luna run still going: 117 ok, 496 left.

- 18:23 UTC: 91 ok total, 522 left. 6 workers doing about 5 pages a minute, no failures. ETA about 1.5-2 h.

- 18:19 UTC: Restarted the Luna run with 6 workers (was 2) to go faster. Same command, `--workers 6`.

- 18:18 UTC: Luna run going: 69 ok total (2 by Luna so far, about 2-3 min per page), 544 left.

- 18:13 UTC: Codex CLI 0.177.4 installed (already signed in with ChatGPT). `luna` alone is rejected; `gpt-6-luna` works. Added `--backend codex` (now default). 62 tests pass. Full run started.

- 18:10 UTC: Freebuff installed (no headless mode). Wrote freebuff/TASK.md + remaining.txt and `--import-written`. 61 tests pass.

- 18:06 UTC: opencode free limit hit after 35 DeepSeek pages. Run stopped cleanly; 67 ok total, 546 left.

- 17:49 UTC: 42 pages done (10 by DeepSeek), run going, no failures since restart.

- 17:43 UTC: Full DeepSeek run started (580 pages). Progress file created.
- 17:42 UTC: DeepSeek works via stdin; test page 56.digital ok (about 2 min, 5k tokens of HTML).
- 17:30 UTC: DeepSeek runs failed: attached file not found, then hung on file permission. Fixed.
- 17:11 UTC: Sonnet full run stopped by user after 32 pages. Switched to DeepSeek via opencode.
