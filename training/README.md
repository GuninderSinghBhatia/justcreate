# training/

Data for the fine-tuned per-image model (build spec §3.14, §5 Phases 14–15): screenshot + Measured JSON in,
DESIGN.md out. The model copies the measured values and writes the taste.

## Phase 14: dataset rebuild

Source: [`guninder07/screenshot-to-design-md`](https://huggingface.co/datasets/guninder07/screenshot-to-design-md),
511 screenshot → DESIGN.md pairs (460 train / 51 test, split by brand).

```sh
# once
cd training && npm install && npx playwright install chromium

# 1. the site list (downloads the source dataset into the HF cache if needed)
cd apps/worker
uv run --group dataset python ../../training/build_dataset.py sites

# 2. render every site and run the extension's DOM measure tools on it (resumable; ~25 min at 6 at a time)
cd ../../training
node render_sites.mjs --sites out/sites.json --out out/render --concurrency 6
node render_sites.mjs --sites out/sites.json --out out/render --retry-failed   # errors and bot walls, once more

# 3. build: Measured JSON inputs + targets aligned to the measured values
cd ../apps/worker
uv run --group dataset python ../../training/build_dataset.py build [--pixels-fallback] [--push <user>/<repo>]
```

| file | does |
|---|---|
| `render_sites.mjs` | Playwright/Chromium, 1280×800, DPR 1, consent banners dismissed; bundles `apps/extension/lib/measure/dom.ts` (the extension's own code) and runs `measurePage({scope: 'page'})`; flags bot walls and error pages. Writes `out/render/<brand>/{shot.png, dom.json, render.json}`. |
| `align.py` | Parses both source front-matter shapes; rewrites each target to one canonical front matter from the measured values; snaps hexes and font families in the prose; `value_fidelity()` (Phase 15's metric). |
| `build_dataset.py` | Joins renders with the source rows, filters (blocked, blank, redesigned since the DESIGN.md was written), writes an ImageFolder dataset with `metadata.jsonl`, `report.json` and a dataset card to `out/dataset/`. `--push` uploads it as a private Hub dataset. |

Prompts use `worker.measure.prompt_block()`, the exact block the worker sends at inference, so training and
inference inputs match.

Tests: `cd apps/worker && uv run --group dataset pytest ../../training/tests`.
