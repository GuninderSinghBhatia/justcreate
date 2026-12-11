# JustCreate — Production Build Spec

> Purpose: a build spec to hand to an LLM coding agent, one phase at a time.
> Rule for the agent: implement only the phase you are given, write tests for it, show the diff before committing, and change nothing outside its scope.

---

## 0. Product summary

JustCreate is a **local-first desktop app** for collecting visual inspiration and turning it into a `design.md` spec.

- **Browser extension** (Chrome Web Store): the user saves images from any web page.
- **Desktop app** (installed with one installer): stores images on a local board, groups them, and runs the AI pipeline.
- **Fine-tuned model** (hosted on Hugging Face, OpenAI-compatible API): writes `design.md` and cluster names.
- **Per-image analysis**: stays on the current provider (Anthropic / Groq / Gemini) for now.

Everything runs on the user's computer except the model calls.

---

## 1. Open decisions (settle before the phase that needs them)

| # | Decision | Options | Default if unanswered |
|---|---|---|---|
| D1 | How users get model access | (a) Gateway backend holds the HF key; (b) user brings own key | (a) Gateway — never ship our key in the installer |
| D2 | Extension ↔ app channel | (a) Native messaging; (b) localhost server + pairing token | (a) Native messaging |
| D3 | Browsers to support | Chrome only / + Edge, Brave | Chrome + Edge |
| D4 | Fallback when HF model fails | Online provider / local model (Ollama) / clear error | Online provider |
| D5 | Cross-device sync | One device only / cloud sync | One device only |
| D6 | Per-image analysis | Current online provider / local vision model | Current online provider |

---

## 2. Architecture overview

```
[Web page] → [Browser extension] ──native messaging──→ [Desktop app]
                                                          ├─ Sync service (inbox, dedupe)
                                                          ├─ Local storage (files + SQLite)
                                                          ├─ Board UI
                                                          ├─ Job queue + workers
                                                          └─ LLM client ──HTTPS──→ [Gateway] ──→ [HF Inference Endpoint]
                                                                                    └─ fallback → [Anthropic / Groq / Gemini]
```

---

## 3. Components to build

### 3.1 Browser extension
- Manifest V3, published on the Chrome Web Store (fixed extension ID).
- "Save to JustCreate" via right-click menu and hover button.
- Captures: image bytes or URL, page URL, page title, alt text, timestamp.
- Sends to the app via `chrome.runtime.connectNative` (D2).
- **Offline queue:** if the app isn't reachable, store items in IndexedDB and retry with backoff when it comes back.
- **Handshake on connect:** exchange extension version and app version; show "Please update" if incompatible.
- Chunk images larger than the message limit (native host → extension max 1 MB per message).
- Status badge: connected / queued (n) / error.

### 3.2 Installer
- One installer per OS (Windows `.exe`/`.msi`, macOS `.pkg`/`.dmg`).
- Installs the desktop app.
- Registers the **native messaging host manifest** for Chrome (and Edge per D3), with `allowed_origins` = our extension ID.
- Registers the extension for "external install" so the browser prompts the user to enable it on next launch.
- At the end, opens the Web Store page as a backup step with a short "Click Add to Chrome" screen.
- Code-signed (Windows Authenticode, macOS notarization).
- Auto-update channel for the app.
- Uninstaller removes the host manifest and registrations.

### 3.3 Sync service (inside the app)
- Receives messages from the native host.
- Validates the message shape (schema) and size.
- Computes a SHA-256 hash → skips duplicates (idempotent).
- Writes the image to `~/JustCreate/library/<hash>.<ext>` and the metadata to SQLite.
- Acknowledges each item back to the extension with its ID and status.
- Emits an event so the board updates live.

### 3.4 Local storage
- SQLite tables: `images`, `boards`, `clusters`, `jobs`, `llm_cache`, `usage`.
- Migrations versioned.
- Files on disk; DB stores paths only.
- Backup/export of a board as a folder or zip.

### 3.5 Board UI
- Grid of saved images, boards, drag to organize.
- Show clusters and their AI names.
- "Generate design.md" button → shows streaming output.
- Job status panel (queued / running / failed / retry).

### 3.6 Job queue + workers
- Persistent queue in SQLite (survives app restart).
- Job types: `analyze_image`, `name_clusters`, `write_spec`.
- Priorities (user-clicked jobs before background jobs).
- Concurrency limit per provider (semaphore).
- Backpressure: pause intake when the queue is too long.
- Dead-letter state for jobs that failed all retries; user can retry them.

### 3.7 LLM client (worker/llm.py)
- Providers: `anthropic`, `groq`, `gemini`, **`hf`** (new).
- `hf` uses the OpenAI-compatible chat completions API: `HF_BASE_URL`, `HF_API_KEY`, `HF_MODEL`.
- Task routing: `write_spec` and `name_clusters` → `hf` when `LLM_PROVIDER=hf`; `analyze_image` stays on the current provider.
- Fallback to current providers if the HF key is missing or the endpoint fails (D4).
- Uses the **large prompt budget** for `hf`.
- **Structured output:** validate against the existing Pydantic schema. If JSON-schema mode isn't supported, put the schema in the prompt, parse, and retry once on bad JSON.
- Async HTTP with connection pooling and keep-alive.
- Streaming (SSE) for `write_spec`.

### 3.8 Reliability layer (wraps every LLM call)
- Timeouts: separate connect and read timeouts.
- Retries: exponential backoff + jitter, honour `Retry-After`, retry only on 429 / 5xx / timeouts.
- Circuit breaker per provider (open after N failures, half-open probe after cooldown).
- Client-side rate limiter: token bucket for requests/min and tokens/min.
- Idempotency key per job so retries don't duplicate results.
- Warm-up ping to the HF endpoint on app start (handles scale-to-zero cold starts).

### 3.9 Cache
- Response cache keyed by hash(model + prompt + inputs); stored in `llm_cache`.
- TTL and manual "regenerate" bypass.

### 3.10 Gateway backend (if D1 = a)
- Small HTTPS service that holds the HF key.
- User auth (API token issued at sign-up / login).
- Per-user rate limits and daily token budgets.
- Forwards requests to the HF endpoint and streams responses back.
- Logs usage (no image or prompt content).

### 3.11 Security
- Secrets in the OS keychain (Windows Credential Manager / macOS Keychain), not plain files, in the installed app.
- HTTPS only.
- Never log API keys, images or full prompts.
- Native host accepts only our extension ID.
- Validate and size-limit every incoming message.

### 3.12 Observability
- Structured JSON logs with a request ID per job.
- Metrics: latency p50/p95, TTFT, tokens/sec, error rate, retries, cache hit rate, tokens used.
- Local log viewer in the app + opt-in crash reports.

### 3.13 Config
- `.env` for development; keychain + settings screen for the installed app.
- Env vars: `LLM_PROVIDER`, `HF_BASE_URL`, `HF_API_KEY`, `HF_MODEL`, plus existing provider keys.
- Pinned model versions.

### 3.14 Measure tools (exact colours, fonts and shape — code, not the model)
Vision models can't read exact hex codes or font names (patching + resizing blur them), so code measures them and the fine-tuned model only writes taste.

**Input A — webpage (extension, exact values)**
- `measure_colors_dom`: computed `background-color`, `color`, `border-color` of visible elements, weighted by on-screen area; CSS variables (`--primary`, `--brand`…). Roles: body bg → canvas, body text → ink, primary button → cta, links → link, cards → surface.
- `measure_fonts_dom`: computed `font-family`, size, weight, line-height, letter-spacing for h1–h3, body, button, code; keep the font actually loaded (`document.fonts`), not the first in the stack. Output a type scale (display, heading, body, label, mono).
- `measure_shape_dom`: border-radius, gaps, padding → `rounded` and `spacing` scales.

**Input B — plain image (no DOM)**
- `measure_colors_image`: upgrade `worker/palette.py` — 256 px sample, k-means in Lab colour space, ignore anti-aliased text edges, role heuristics (largest area = canvas, highest-contrast text = ink, most saturated small area = accent), WCAG contrast check.
- `measure_fonts_image`: OCR text regions → crop glyphs → classify category (serif, geometric sans, grotesk, mono, display) + 3 nearest Google Fonts, labelled "similar to", with confidence.

**`measure()` in the worker**
- Uses DOM data when present, otherwise pixels; returns one Pydantic model:
  `{source: dom|pixels, colors{role: hex}, fonts{role: {family, size, weight}}, rounded, spacing, confidence}`.

**Model's job (fine-tuned Qwen3.5-4B, per-image extractor)**
- Input: screenshot + Measured JSON (in the prompt).
- Output: DESIGN.md that copies the measured values exactly and writes mood, style, layout, hierarchy, Do's and Don'ts and design language.

**Flow**
```
extension / upload → measure tools (code) → Measured JSON ┐
screenshot ───────────────────────────────────────────────┴→ fine-tuned model → DESIGN.md
```

**Metrics**
- Value fidelity: measured values copied correctly (target ~100%).
- Role sensibility: right colour used as canvas / ink / cta.
- Plus: front_matter_valid, sections_complete, design_language_acc, cut_off, repeat rate, latency.

---

## 4. Testing plan
- Unit tests for every component (`tests/test_llm.py` for the HF provider).
- Mock HF endpoint for local tests (no real key needed).
- Contract tests: the API response shape we rely on.
- Fault injection: 429, 503, timeouts, bad JSON, truncated stream.
- Extension ↔ app integration test (app closed, reopened, duplicate image, large image).
- Load test near rate limits.
- Installer test on clean Windows and macOS machines.

---

## 5. Build phases (give the LLM one at a time)

1. **HF provider** in `worker/llm.py` + `worker/config.py`, routing, fallback, structured output, tests, `.env.example`.
2. **Reliability layer**: timeouts, retries, rate limiter, circuit breaker, idempotency.
3. **Job queue + workers** with persistence, priorities, dead-letter.
4. **Cache + streaming** for `write_spec`.
5. **Local storage + sync service** (SQLite, dedupe, acks).
6. **Browser extension** (capture, offline queue, handshake, chunking).
7. **Native messaging host + installer** (registration, external install, signing, auto-update).
8. **Gateway backend** (if D1 = a): auth, per-user limits, budgets, streaming proxy.
9. **Security + observability** (keychain, logs, metrics).
10. **End-to-end tests + release.**
11. **Measure tools — DOM:** colour, font and shape capture in the extension content script (`getComputedStyle`).
12. **Measure tools — image:** upgraded `palette.py` (Lab k-means, roles, contrast) + font OCR and classification in the worker.
13. **`measure()` + Measured JSON** wired into the worker before the model call.
14. **Dataset rebuild:** re-render the 511 sites with Playwright, run the DOM tools, add Measured JSON to each input, align target front matter to measured values.
15. **Retrain + evaluate** with value fidelity and the existing metrics.

## 6. Definition of done (every phase)
- Tests pass locally.
- No changes outside the phase scope.
- Diff shown and approved before commit.
- New env vars documented in `.env.example`.
