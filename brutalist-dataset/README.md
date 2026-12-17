# brutalist-dataset

This pipeline builds a dataset for the JUSTCREATE brutalist code model, which generates self-contained
brutalist HTML/CSS from a brief. See the [model plan](justcreate-brutalist-code-model-plan.md).

Keep crawl output, screenshots, datasets, run logs, and model weights in gitignored local storage.
Baseline notebooks are in `notebooks/` and experiment scripts are in `experiments/`.

## Setup (Windows, Python 3.11)

```powershell
uv venv --python 3.11 .venv
uv pip install --python .venv -r requirements.txt
.venv\Scripts\python -m playwright install chromium
```

Keep this folder at a short path: the venv's native modules (greenlet, used by Playwright) fail to
load from very long Windows paths.

## Run

Every stage runs on the 20-site pilot first (`--scope pilot`, sites listed in `data/pilot.txt`),
then on everything (`--scope all`). Every stage is resumable: per-site status lives in
`data/state.sqlite` and finished sites are skipped on rerun.

```powershell
# Stage 1: index -> data/index.jsonl, thumbnails -> data/thumbs/, interview pages -> data/details/
.venv\Scripts\python -m src.index_scraper --scope pilot
.venv\Scripts\python -m src.index_scraper --scope all

# Stage 2: homepages -> data/raw/<domain>/ (rendered.html, styles.css, desktop_1440.jpg, mobile_390.jpg, meta.json)
.venv\Scripts\python -m src.fetch_site --scope pilot
.venv\Scripts\python -m src.fetch_site --scope all
.venv\Scripts\python -m src.fetch_site --scope all --retry-errors

# Tests
.venv\Scripts\python -m pytest
```

## Crawl rules

- User-Agent: `JUSTCREATE-dataset-research/0.1` (descriptive, no contact details).
- robots.txt is honoured for every URL; a disallowed site is recorded as `blocked` and skipped.
  A robots.txt `Crawl-delay` is honoured (brutalistwebsites.com asks for 3 s).
- At least 1 s between our own requests to a host (robots.txt, page navigation); one host at a time.
  The browser loads the page's own sub-resources (CSS, images, fonts) as a normal visit would.
- 15 s budget per page for load + network idle. The 390 px screenshot reuses the same page load
  (viewport resized), so each site is visited once.
- Status per site: `ok`, `dead` (DNS/connection/TLS failure, 404/410/5xx), `blocked` (robots.txt,
  401/403/429, bot challenge), `timeout`, `error`. Sites that are not `ok` keep the index thumbnail
  as their only screenshot.

## Layout

```
src/common.py          paths, state.sqlite, robots.txt, rate limiter, JSONL
src/index_scraper.py   stage 1
src/fetch_site.py      stage 2
tests/                 unit tests + a local end-to-end fetch of tests/fixtures/site
data/                  gitignored output
```

## Cleaning, scoring, normalising and rendering

Run from the project root with the virtual environment active.

~~~powershell
python -m src.clean --scope all
python -m src.scanner --scope all
python -u -m src.sol_fast
python -m src.scanner --tier tierB --scope all
python -m src.render_gate --scope pilot
~~~

Fetch and clean accept --shard i/N, for example 0/2 and 1/2 in separate terminals.
The Sol runner uses up to eight parallel workers, checks account usage while dispatching,
and resumes after the five-hour reset. It stops at 85% weekly usage. Avoid concurrent runners.
For one explicit batch use python -m src.normalise --scope example.org --backend codex --workers 1
with an indexed domain and an appropriate --cap-usd for historical API-equivalent spend.
Direct normalise calls bypass the runner's account checks.

The render pilot accepts --tokenizer PATH to a local Qwen3.5-4B tokenizer.json.
Outputs are data/render_pilot.jsonl and data/screenshots/<domain>/*.png.
RGB grid distance is a review signal only. After rendering, run ..\apps\worker\.venv\Scripts\python.exe -m src.similarity --scope all
with the existing OpenCLIP environment and cached ViT-B-32 weights. Use --scope pilot for the pilot.
CLIP similarity below 0.65 or a match outside the top quarter (minimum three) flags manual review.
The thresholds are provisional. Open data/review.html to inspect side-by-side pairs.
For a live sol_fast run, python -u -m src.follow_render repeats full checks using cached outputs.
