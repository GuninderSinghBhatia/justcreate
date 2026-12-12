# End-to-end tests

These tests run the real processes wherever JustCreate has a process boundary. Unit tests for each part live in `apps/*/tests`.

| Suite | What runs for real | Covers |
|---|---|---|
| `test_llm_chain.py` | The gateway process (its own venv), a mock HF endpoint over HTTP, and the worker's `llm.structured` (reliability, metrics). Claude, the fallback, is mocked through `ANTHROPIC_BASE_URL`. | **Contract**: the request the endpoint receives and the reply the gateway returns, checked field by field (`contract.py`). **Faults**: 429 + Retry-After, 503, an endpoint timeout (the gateway answers 504), a worker read timeout, bad JSON (asked again), a truncated stream (retried with the same idempotency key), no JSON-schema mode (schema goes in the prompt), endpoint down, gateway down, daily budget used up (falls back at once). Also checks that gateway logs hold no prompts, replies or keys. |
| `test_capture_chain.py` | `python -m worker app` (desktop app) and `python -m worker.native_host`, started per connection the way Chrome starts it. | App closed → `busy`; app opened → an 8 MB image in 22 chunks, stored byte for byte; app restarted → duplicate with the same id; a crashed app (stale `app.json`) → `busy`; six captures in one connection; the app's own size limit; a caller that isn't our extension is refused. |
| `test_load.py` (`-m load`) | Gateway + mock endpoint + worker client, 8–12 threads. | Client limiter matched to the gateway's limit (150 calls at 120/min); no client limiter (the gateway holds the endpoint to 60/min and every call still gets an answer); in-flight cap matched with a slow endpoint. Use `-s` to print latency p50/p95, 429s, retries and fallbacks. |
| `browser/capture.mjs` | The built extension in Playwright's Chromium → the native host → the desktop app. | A 9.7 MB image saved from the hover button, badge connected; app closed → queued (badge `1`); app reopened → delivered; same image again → nothing new stored. |
| `browser/measure.mjs` | The extension's DOM measure tools (`apps/extension/lib/measure`) in Chromium on a fixture page with known styles, then the built extension's content script answering `measure`. | Canvas, ink, muted (rgba composited), heading, link, CTA (an oklch colour, as painted), surface and border exact; hidden elements and our own overlay ignored; colour CSS variables; rendered font = the loaded web font / the installed one, not the missing first entry; sizes, weights, line heights, letter spacing; radius and spacing scales; region and page scope. |
| `installed_smoke.py` | An **installed** app and host (release workflow, on clean Windows and macOS runners). | The app started after install, the host sends hello, saves a capture and reports the duplicate, and refuses a foreign extension. |

## Running them

```sh
cd apps/gateway && uv sync                                   # once: the gateway's venv
cd apps/worker
uv run --group dev pytest ../../e2e -q                       # contract, faults, capture chain (~1 min)
uv run --group dev pytest ../../e2e -q -m load -s            # load near the rate limits (~40 s)

npm run build -w extension                                   # from the repo root
cd e2e/browser && npm install && npx playwright install chromium
node capture.mjs                                             # opens a browser window; ~1–2 min
node measure.mjs                                             # ~15 s
```

No real key is needed. The browser test registers its host only for the test browser: on Windows it adds an HKCU key and removes it at the end, and elsewhere it writes into the throwaway profile.

**A real endpoint:** set `E2E_LIVE_BASE_URL` (its `…/v1` URL), `E2E_LIVE_API_KEY` and `E2E_LIVE_MODEL`, then run `pytest ../../e2e -k live`. This checks the HF endpoint, or the deployed gateway with a `jcg_` token, against the same contract.

CI runs all of this on every push (`.github/workflows/e2e.yml`), and the release workflow runs it before it builds the installers.
