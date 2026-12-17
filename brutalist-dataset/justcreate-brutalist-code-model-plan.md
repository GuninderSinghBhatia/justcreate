# JUSTCREATE: Brutalist Code Model Plan

Status: design agreed 2026-12-14. Private, learning-only project (not commercial).
Separate track from the taste model (DESIGN.md). This one outputs **code**.
LLD diagrams: https://jojopen.com/guninder/jojo/justcreate-taste-model-lld-6vmqq5aq

---

## 1. Goal

Add a **brutalist special-design** feature to JUSTCREATE: the user types a plain-text brief ("I need a brutalist design for a zine shop") and a fine-tuned LLM returns the **code for that specific UI** (a self-contained HTML file with CSS and minimal JS).

- Phase 1: **text brief in, code out.**
- Phase 2: **screenshot in, code out**, reusing the same dataset (every page already has a rendered screenshot).

Training source: the sites listed on https://brutalistwebsites.com/ (about 1,600 entries; each entry has a thumbnail at `/_img/<domain>.jpg`).

### Non-goals
- Not a general web-design model; brutalist only.
- No DPO, judge model or user feedback loop in this version.
- No public release of the data or the weights.

### Anti-goals (failure even if it "works")
- The model memorises and regurgitates real sites (copy, brand names, images).
- Output looks like generic AI slop dressed up as "brutalist" (rounded cards, gradients, soft shadows).
- Output that does not render, or depends on external files and CDNs.

---

## 2. Decisions log

| # | Decision | Source |
|---|----------|--------|
| 1 | Source = brutalistwebsites.com; scrape the listed sites, extract their code | user |
| 2 | Phase 1 input = text brief; output = brutalist code for that UI | user |
| 3 | Phase 2 = screenshot to code (later) | user |
| 4 | Dataset and weights stay private | user |
| 5 | "Do whatever makes the dataset better" (design below) | user |
| 6 | JUSTCREATE keeps both the Board system and the new Prompt-type system, switchable with one click | user |

### Claude's calls (user to veto)
- Train on **normalised** code (clean, self-contained, generic placeholder content), not raw scraped HTML.
- Briefs are **generated** from each page (2-3 per page, different styles and lengths).
- A capped share (about 20-30%) of synthetic examples may be added to cover purposes the real sites do not.
- Stay on Qwen (consistent with the earlier decision); text-only for phase 1, a Qwen vision model for phase 2.
- Split train/test by site.

---

## 3. Why raw scraped code is a bad training target

Most of these sites are old, hand-built or heavily customised. Raw homepage code usually has:

- external CSS/JS/fonts/images that will not load, so the page cannot be rendered or learned from;
- tracking, analytics, cookie banners, ads, third-party widgets;
- huge inlined blobs (base64 images, minified bundles) that blow past context limits;
- the site's real copy, names and brands, which invites memorisation;
- JS-rendered content missing from the raw HTML.

So the dataset is built in **two layers**:

- **Tier A (raw):** the cleaned scrape, kept for reference and for style analysis.
- **Tier B (normalised, the training target):** a self-contained, compact HTML/CSS file that keeps the site's brutalist design language and structure, with generic placeholder content.

---

## 4. Architecture

### 4.1 Inference

```
User brief (text) [+ optional sub-style tag, e.g. raw-html | neo-brutalist | mono-grid]
  -> Brutalist code model
  -> single self-contained HTML file
  -> JUSTCREATE preview (sandboxed iframe) + download
```

### 4.1.1 JUSTCREATE UI: "Juice-style" create screen

Modelled on how Juice's create page works (https://tryjuice.ai/create): one prompt box, a few option chips, several designs per run, and a gallery where everything you make is kept.

What Juice does (observed from its public create page and public write-ups):
- A single **prompt box** ("Describe a page in the box below and Juice designs it").
- Option chips: **page type** (Landing page, Web app, Mobile, Slides), the **model** (juice-1), a **style** dropdown (Any style), and a **count** (3 designs).
- Generation is an **async job**: submit, status goes pending, processing, completed, and the page appears when done. Output is a full HTML file with CSS and JS inline. Runs take minutes, so the UI must show progress.
- A **gallery** ("Your designs will live here") that keeps everything created.
- A separate API and MCP exist, which is not needed for JUSTCREATE.

JUSTCREATE version (Brutalist create screen):
- **Two modes, one click apart:** JUSTCREATE keeps its existing **Board** mode (the image inspiration board and its pipeline) and gains the new **Prompt** mode (this create screen). A mode switch (segmented toggle, always visible in the top bar) swaps between them with a single click.
  - Both modes stay fully working; the Prompt mode must not change or break anything in Board mode.
  - Switching never loses work: each mode keeps its own state (board contents and selection; prompt text, chips, running jobs and results) while you are in the other mode. Running generation jobs continue in the background.
  - The last-used mode is remembered across launches.
- **Prompt box** at the centre: "Describe the page, brutalist style".
- **Chips under it:** page type (Landing page enabled; Web app, Mobile, Slides shown as "coming later", because the dataset is mostly homepages), **model** (Brutalist-1 local/HF, or Claude Sonnet stand-in), **style** dropdown (Any style, raw-html, mono-terminal, neo-brutalist, swiss-grid, anti-design, editorial-brutal), **designs: 1 / 2 / 3**.
- **Generate** creates a job. Status cards show queued, generating, done or failed per design, with a running timer and a cancel button.
- **Results grid:** each finished design is a live thumbnail card (sandboxed iframe at reduced scale). Click opens a full view with **Preview** (desktop/mobile width toggle) and **Code** tabs, plus **Download .html**, **Open in browser**, **Regenerate**, and **Make variations**.
- **Gallery/history:** every design is saved locally with its brief, style, model and time, searchable and deletable.
- **Variants:** "3 designs" means three samples from the same brief at different temperatures and seeds, with the sub-style set to Any so they differ in look.
- **Safety:** sandboxed iframe without `allow-same-origin`, CSP that blocks external requests, generated code never runs in the app's own context, output checked to be a single HTML document.
- **Model access** goes through the app's existing LLM-provider layer (the same one used for the `hf` provider), behind one interface with two backends: Claude Sonnet with a brutalist system prompt (works today) and the fine-tuned model on HF (placeholder until hosted). Switching backends needs no UI change.
- **Differences from Juice (deliberate):** brutalist only; no generated photography (images are placeholders or inline SVG); no multi-page consistency in v1 (a later extension).

### 4.2 Training data pipeline

```
brutalistwebsites.com index -> list of sites + thumbnails
-> fetch each site (rendered HTML, CSS, screenshot)
-> Tier A cleaning (drop trackers, dead sites, oversize)
-> Claude Sonnet normalises to Tier B (self-contained, generic content)
-> render check (Chromium, 2 viewports) + screenshot
-> brutalism rule scan
-> Claude Sonnet writes 2-3 briefs per page
-> dataset JSONL {brief, sub_style, code}  (+ screenshot kept for phase 2)
```

---

## 5. Data collection

### 5.1 Index
Scrape the homepage for entries: `site_url`, `domain`, `title/label`, `thumbnail_url`, and the site's own detail page (`brutalistwebsites.com/<domain>`, which exists for some entries and may carry notes or an interview).

### 5.2 Per-site fetch
For each site capture:
- **Rendered DOM** after JavaScript runs (headless Chromium, wait for network idle, cap at ~15 s).
- **All CSS** (linked and inline), resolved and inlined.
- **Full-page screenshot** at desktop (1440 px) and mobile (390 px). Fall back to the thumbnail if the site is dead.
- Metadata: final URL, HTTP status, page weight, fonts used, whether the page uses JS frameworks.

Where to run it: the shell in this workspace can only reach an allowlist of hosts, so the crawl should run **on your machine or in Colab** (Playwright), or through Firecrawl for blocked pages. Rate-limit (1-2 requests per second per host, one host at a time), honour robots.txt, and make the crawl resumable.

### 5.3 Scope
- Homepage only for v1 (one site, one example). Inner pages are an optional extension and need the same pipeline.
- Expect a large drop-off: dead domains, parked pages, Flash-era sites, pure image sites, login walls. Plan for **roughly 800-1,100 usable pages** out of 1,600.

---

## 6. Dataset quality (what makes it better)

### 6.1 Tier A cleaning (hard filters)
Drop a page if:
- the domain is dead, parked or redirects to a different site;
- the page is mostly an image, video, Flash or canvas with little real markup;
- rendered HTML after cleaning exceeds the size cap (start: 60 KB or ~12k tokens);
- it is a framework-heavy app shell with little static markup (empty root div).

Strip: analytics and tracking scripts, ads, cookie banners, chat widgets, base64 blobs, source maps, HTML comments.

### 6.2 Tier B normalisation (Claude Sonnet)
Sonnet rewrites each cleaned page into a compact, self-contained file:

- **One HTML file**, CSS in a `<style>` block, only the JS that is essential to the look or interaction.
- **No external requests**: system or generic font stacks (or a short list of allowed web-safe fonts), no CDNs, images replaced by styled placeholder blocks or inline SVG.
- **Keep what makes it brutalist:** structure, grid or lack of one, typography choices, colour decisions, borders, spacing, deliberate "ugliness", odd interactions.
- **Replace content:** generic placeholder copy appropriate to the page's purpose, no real names, brands, or quotes.
- Keep it **compact**: target 2k-6k tokens.
- Output only code, no commentary.

Safeguards:
- Compare the normalised page's screenshot with the original's; reject if they look unrelated (embedding distance too large).
- Do not "fix" the design into something polite: the prompt must say to **preserve roughness**.

### 6.3 Render gate
Each Tier B file must:
1. Render in headless Chromium with no console errors and no failed requests.
2. Produce a non-blank screenshot at 1440 px and 390 px (no horizontal scroll at 390 px unless the original design depends on it).
3. Stay within the token cap.

The two screenshots per page are saved: they become the **phase 2 dataset** for free.

### 6.4 Brutalism scanner (rule-based)
Tag each page with measured features, and use them as metadata and as a sanity check:
- Hard borders (1-4 px solid, high contrast), zero or tiny border radius
- Hard offset shadows (no blur) vs no shadows
- System, monospace or serif default fonts; very large or very small type
- Flat colour (black/white/primary or clashing colours), no gradients
- Visible grid, tables as layout, raw default elements (default buttons, links)
- Asymmetry, overlapping blocks, oversized type, dense text walls

Reject or flag pages that trip **soft-UI tells**: gradients, blur or glass effects, rounded-xl cards with soft shadows, pill badges. (This reuses the slop idea from the taste plan, inverted: brutalism is the opposite of polished SaaS.)

### 6.5 Sub-style labels
Auto-label each page with a sub-style so the user can steer:
- `raw-html` (default browser look, minimal CSS)
- `mono-terminal` (monospace, terminal feel)
- `neo-brutalist` (hard shadows, bold borders, flat bright colours)
- `swiss-grid` (rigid grid, huge type)
- `anti-design` (deliberately chaotic, overlapping)
- `editorial-brutal` (serif, text-heavy, stark)

Sonnet proposes the label; the scanner features confirm it.

### 6.6 Brief generation (Sonnet)
For each Tier B page, Sonnet writes **2-3 briefs** as if from a real user, varying style and length:
- short and vague ("brutalist site for a record label")
- medium with purpose and sections ("a brutalist portfolio for a photographer, needs a project list and contact")
- detailed with constraints ("black and white, monospace, no images, a table-based project index")

Rules: the brief describes the **purpose and requirements**, never the original site's real name or text. Include the sub-style tag in some briefs and omit it in others so the model learns to choose one.

### 6.7 Synthetic top-up (optional, capped)
Real sites skew toward art, music, zines and portfolios. To cover shops, SaaS-ish tools, docs, forms and dashboards in a brutalist way, Sonnet generates extra examples **grounded in 3-5 real Tier B pages as style references**. Cap at 20-30% of the dataset, label them `synthetic: true`, and keep them out of the test set.

### 6.8 Dedupe and balance
- Near-duplicate removal (HTML structure hash plus screenshot embedding).
- Cap examples per sub-style so one look does not dominate.
- Cap examples per purpose category.

---

## 7. Dataset format and split

### 7.1 Phase 1 example

```
SYSTEM: You write brutalist web UIs as a single self-contained HTML file.
USER:   [style: neo-brutalist]   <- optional
        I need a brutalist design for a zine shop: product list, cart, contact.
ASSISTANT: <!doctype html> ... (Tier B code)
```

### 7.2 Phase 2 example (later)

```
USER: <screenshot image> "Recreate this page as brutalist HTML/CSS"
ASSISTANT: <code>
```

### 7.3 Split
- **By site**: no site appears in more than one split.
- About 90% train / 5% val / 5% test.
- Test set is **real pages only** (no synthetic).
- Test briefs should include some purposes that are rare in training, to check generalisation.

### 7.4 Expected size
~800-1,100 pages x 2-3 briefs = **roughly 2k-3k examples**, plus capped synthetic. That is small, so:
- use LoRA with a modest rank and few epochs;
- watch for memorisation (see eval);
- consider training on page-level groups (all briefs for one page in the same split).

---

## 8. Training

### 8.1 Phase 1: text to code
- Base: Qwen3.5-4B (text). A code-specialised Qwen is a reasonable alternative if the 4B model struggles; decide after the baseline.
- Method: QLoRA/LoRA SFT.
- Max sequence length: set from measured token counts (target 6k-8k total including the brief). Drop examples that do not fit rather than truncating code.
- Starting points: LoRA r=16-32, lr 1e-4 to 2e-4, 2-3 epochs, effective batch 16. Checkpoint each epoch, track train/val loss.
- Colab T4 constraint: long code sequences are memory-heavy; use gradient checkpointing, 4-bit loading, and a lower max length if needed.
- Push adapter and merged model to **private** Hugging Face repos.

### 8.2 Phase 2: screenshot to code
- Base: a Qwen vision model (your existing vision LoRA experience carries over).
- Data: the saved screenshots paired with Tier B code (reuse, no new scraping).
- Start after phase 1 ships.

---

## 9. Evaluation

Run on held-out sites and held-out briefs.

| Metric | How |
|--------|-----|
| Render success | renders in Chromium, no console errors, no external requests |
| Responsive | no horizontal overflow at 390 px |
| Brutalism score | rule scanner (section 6.4): hard borders, no gradients, flat colour, etc. |
| Soft-UI tells | count of gradients, blur, rounded cards; lower is better |
| Brief adherence | required sections from the brief appear (checked by simple keyword and structure rules; optionally a Sonnet check on a small sample) |
| Diversity | same brief sampled several times gives different looks; different briefs give different looks |
| Memorisation | n-gram and screenshot-embedding overlap with any training page; must be low |
| Size and sanity | no truncated code, no unclosed tags, within token cap |
| Hand review | read and view 20 outputs per checkpoint, score 1-5 |

Baselines: the untuned base model, and the base model with a good few-shot brutalist prompt. The tuned model has to beat both on brutalism score and render success without losing brief adherence.

---

## 10. Build order

1. **Index scraper** for brutalistwebsites.com (list, thumbnails, detail pages).
2. **Site fetcher** (Playwright): rendered DOM, inlined CSS, two screenshots, metadata; resumable, rate-limited. Run locally or in Colab.
3. **Tier A cleaner** and hard filters.
4. **Brutalism scanner** with unit tests on a handful of known brutalist and known polished pages.
5. **Sonnet normaliser** (Tier B) with the render gate and the screenshot-similarity check.
6. **Sub-style labelling** and dedupe/balance.
7. **Brief generator** (2-3 per page).
8. **Synthetic top-up** (capped), then dataset assembly, split by site, JSONL export.
9. **Baselines** on the test set.
10. **Phase 1 SFT** in Colab; checkpoints; private HF push.
11. **Eval harness** and hand review; iterate on data before training more.
12. **Integrate** into JUSTCREATE as the "brutalist special design" feature: the Juice-style create screen in section 4.1.1. The UI can be built earlier, against a Sonnet-backed provider, and switched to the tuned model when it is ready.
13. **Phase 2** (screenshot to code) on the saved screenshots.

---

## 11. Risks and mitigations

| Risk | Mitigation |
|------|------------|
| Third-party code is copyrighted | private use only; never publish data or weights; normalise to generic content; memorisation check in eval |
| Many sites dead, parked or JS-only | expect 30-50% drop-off; thumbnail fallback for screenshots; add synthetic top-up |
| Sonnet "improves" the design into polite UI | normaliser prompt says preserve roughness; scanner rejects soft-UI tells; compare screenshots |
| Model memorises the few hundred examples | small LoRA, few epochs, split by site, memorisation metric, placeholder content |
| Code too long for a T4 | cap tokens at 6k-8k, compact Tier B, gradient checkpointing |
| Brief-to-code mismatch (briefs describe things the page lacks) | briefs generated from the normalised page, requirements checked by structure rules |
| Distribution skew toward art/music sites | purpose balancing plus capped synthetic data |
| Crawl blocked from this workspace | run the crawler locally or in Colab; Firecrawl as fallback |

---

## 12. Later (not now)

- Inner pages and multi-page sites.
- Sub-style as a slider or picker in JUSTCREATE.
- Preference tuning (DPO) from user picks.
- Chaining with the taste model (DESIGN.md first, code second).
- Larger base model.

---

## 13. Open items

- Token cap for Tier B (start 6k; adjust after measuring).
- Cost cap for the Sonnet runs (normalising about 1,000 pages plus briefs plus synthetic); estimate after token counting.
- Whether to use a code-specialised Qwen as the base.
- Where the crawl runs (your machine vs Colab).
- Final list of allowed fonts and whether any JS is allowed beyond simple interactions.
