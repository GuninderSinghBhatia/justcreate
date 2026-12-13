# Desktop App (local AI pipeline + Board UI) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the installed desktop app usable on its own: captures saved by the extension are analysed, clustered and turned into design.md locally, in a Board UI window (PRODUCTION-SPEC §3.4–3.6, §3.5).

**Architecture:** Today `jobs.Worker` and `spec.py` talk to Supabase through PostgREST-shaped `db.select/insert/...` calls, so local images are never analysed, and the app's only page is Settings/Metrics/Logs. Task 1 puts a `Library` seam between the job handlers and their data (`SupabaseLibrary` = today's queries, moved unchanged); Task 2 adds `LocalLibrary` over `LocalStore`. The desktop process then runs the same `Worker` on `LocalLibrary` + `SqliteQueue`, publishes job and store events on the existing `/events` SSE stream, and serves a Board UI (vanilla ES modules in `worker/ui_static/`, behind the same session cookie as the settings page) inside a native window.

**Tech Stack:** Python 3.12 / FastAPI / SQLite (existing), onnxruntime (CLIP, new on desktop), scikit-learn (HDBSCAN, new on desktop), pywebview (window), pystray (tray), vanilla JS ES modules, Playwright (`e2e/browser`), PyInstaller + Inno Setup (existing).

**Spec:** [docs/PRODUCTION-SPEC.md](../../PRODUCTION-SPEC.md) §0, §2, §3.3–3.6, §3.11, §6. Current state: [docs/PROGRESS.md](../../PROGRESS.md) Phases 5, 7, 9, 13 ("local images still aren't analysed", "the board UI is a later phase").

## Decisions (defaults used unless you answer; same convention as the spec's D1–D6)

| # | Decision | Default |
|---|---|---|
| D7 | Board UI shell | Native window via **pywebview** (WebView2 on Windows, WKWebView on macOS) + tray icon (Open board / Settings / Quit). No WebView2 runtime → opens in the default browser, as today. |
| D8 | Image/text embeddings on desktop (torch is ~1 GB, excluded from the bundle) | **CLIP ViT-B-32 exported to ONNX** (int8, image + text encoders), downloaded on first use into `JUSTCREATE_HOME/models/` from a pinned URL + sha256. Until it is there (or offline), clustering runs on tags/words only. |
| D9 | Font OCR on desktop (rapidocr pulls in OpenCV, ~80 MB) | **Off** (`MEASURE_FONTS=0` default when `desktop=True`). Page captures already carry DOM fonts; colours are still measured from pixels. |
| D10 | Board UI front-end | **Vanilla ES modules, no build step**, in `worker/ui_static/` (matches the existing page and its strict CSP). Not a port of the Next.js/tldraw canvas. |

## Global Constraints

- Tests pass locally: `cd apps/worker && uv run --group dev pytest` (currently 284/284) and `npm test -w extension`; nothing existing is weakened.
- No changes outside this plan's scope; diff shown and approved before every commit (spec §6).
- Every new env var documented in `apps/worker/.env.example` (spec §6).
- No commit or PR attribution lines (no Co-Authored-By / Generated-with).
- Local-only: the app listens on 127.0.0.1; every new `/api/*` route goes through the existing `ui.py` guards (loopback Host, `X-JustCreate-UI` header, no foreign Origin, session cookie, 16 KB body cap). CSP stays `default-src 'self'`; images served from `/api/images/...`, never `file://`.
- Local user id is the constant `LOCAL_USER = "local"`; nothing on desktop touches Supabase.
- Files on disk, paths in SQLite, relative to `JUSTCREATE_HOME` (spec §3.4). Thumbnails go to `library/thumbs/<image_id>.webp`.
- Store schema changes are new entries in `store.MIGRATIONS` (never edit an applied one).
- Job kinds stay `analyze` / `cluster` / `spec`; priorities as Phase 3 (user-clicked 10, captures 5, background 0).
- The web pipeline (Supabase worker on Modal) behaves exactly as before.

## Review Focus

1. **An image moved to another board while its board is being clustered or specced** → the job uses only images on the board when it reads them; no cluster spans two boards. Test in Task 2 (`test_cluster_ignores_image_moved_mid_job`).
2. **App quit in the middle of a design.md stream** → on restart the job is reclaimed and exactly one version is saved; the UI shows the finished document, not a stale partial. Test in Task 4 (`test_spec_job_reclaimed_after_restart_saves_once`).
3. **No API key and not signed in to the gateway** → images still get fallback tags, Generate design.md produces the no-model draft, and the UI says "Add a key or sign in (Settings)" instead of spinning. Tests in Task 4 (`test_pipeline_without_any_provider`) and Task 6 (`board.mjs` "no provider banner").
4. **CLIP model not downloaded yet, download fails or the machine is offline** → captures are analysed and clusters still appear (tag-based); download retried on next start; a bad sha256 file is deleted, never loaded. Tests in Task 3.
5. **A board with 1 000+ images** → the grid lazy-loads thumbnails (`loading="lazy"`, paged `GET /api/boards/{id}/images?limit=200&after=`), and a burst of captures doesn't drop the UI's event stream (events coalesced per 250 ms). Tests in Task 5 (`test_images_paged`) and Task 6.

---

## File Structure

| File | Responsibility |
|---|---|
| `apps/worker/worker/library.py` (new) | `Library` Protocol, `SupabaseLibrary` (today's PostgREST queries, moved), `LocalLibrary` (over `LocalStore`) |
| `apps/worker/worker/jobs.py` (modify) | `Worker(settings, library, queue)`; every `self.db.*` call becomes a `self.library.*` call |
| `apps/worker/worker/spec.py` (modify) | `run_spec_job / load_board / latest_spec / save_version / load_images` take a `Library` |
| `apps/worker/worker/store.py` (modify) | Migration 3: analyses, embeddings, design_specs, cluster columns, thumbnails, clustered_at; query methods for them |
| `apps/worker/worker/embed.py` (modify) | Backend choice: `TorchClip` (as today) or `OnnxClip`; `get_clip()` may return `None` |
| `apps/worker/worker/models.py` (new) | Download + verify the ONNX CLIP files |
| `apps/worker/tools/export_clip_onnx.py` (new) | One-off: export open_clip ViT-B-32 → int8 ONNX + tokenizer, print sha256s |
| `apps/worker/worker/events.py` (new) | `Events` (moved from sync.py) + `EventQueue` wrapper publishing job events |
| `apps/worker/worker/desktop.py` (modify) | Start job runner threads; window + tray |
| `apps/worker/worker/sync.py` (modify) | Enqueue `analyze` for a newly stored image |
| `apps/worker/worker/board_api.py` (new) | `/api/*` routes for the Board UI |
| `apps/worker/worker/ui_static/board.html`, `board.js`, `board.css`, `api.js` (new) | Board UI |
| `apps/worker/worker/ui_static/index.html`, `app.js` (modify) | Link between Board and Settings |
| `apps/worker/packaging/justcreate.spec`, `pyproject.toml` (modify) | Bundle numpy, sklearn, onnxruntime, provider SDKs, pywebview, pystray |
| `e2e/browser/board.mjs` (new) | Board UI driven in Chromium against a real app on a scratch home |

---

### Task 1: `Library` seam + `SupabaseLibrary` (pure refactor)

**Files:**
- Create: `apps/worker/worker/library.py`
- Modify: `apps/worker/worker/jobs.py`, `apps/worker/worker/spec.py`, `apps/worker/worker/__main__.py`, `apps/worker/worker/evaluate.py` (only if it builds a `Worker`)
- Test: `apps/worker/tests/test_library.py`; existing `test_spec.py`, `test_cluster.py`, `test_measure.py`, `test_drain.py` must pass with only constructor changes

**Interfaces:**
- Produces (`worker/library.py`), all methods synchronous, rows are plain dicts:

```python
class Library(Protocol):
    # references (a local image is presented as a reference row)
    def reference(self, user_id: str, ref_id: str) -> dict | None: ...
        # keys: id, user_id, type, title, source_url, page_url, note, labels, metadata (dict: measured, text, channel, author, altText), thumbnail_path, file_path
    def read_file(self, ref: dict, which: Literal["thumbnail", "original"]) -> bytes | None: ...  # ownership check inside (owned_path on Supabase)
    def save_thumbnail(self, ref: dict, webp: bytes) -> None: ...
    # analyses + embeddings
    def analysis_version(self, ref_id: str) -> str | None: ...
    def cached_analysis(self, user_id: str, image_hash: str, exclude_ref: str) -> dict | None: ...
    def save_analysis(self, row: dict) -> None: ...          # upsert on reference_id
    def save_embedding(self, row: dict) -> None: ...         # upsert on reference_id; vectors as np.ndarray | None
    def analyses(self, user_id: str, ref_ids: list[str]) -> dict[str, dict]: ...  # incl. "picked" (= raw.design_styles)
    def embeddings(self, user_id: str, ref_ids: list[str]) -> list[dict]: ...      # reference_id, image_embedding, text_embedding as np.ndarray | None
    def analysed_ids(self, ref_ids: list[str]) -> set[str]: ...
    def fallback_analyses(self, model_version: str) -> list[dict]: ...            # reference_id, user_id
    def set_inferred(self, ref_id: str, inferred: dict) -> None: ...
    # boards + clusters
    def board(self, user_id: str, board_id: str) -> dict: ...                       # id, name, clustered_at
    def boards_of(self, ref_id: str) -> list[str]: ...
    def board_reference_ids(self, user_id: str, board_id: str) -> list[str]: ...
    def clusters(self, user_id: str, board_id: str) -> list[dict]: ...             # id, name, summary, status, source, cluster_members: [{reference_id, score}]
    def replace_clusters(self, user_id: str, board_id: str, stale_ids: list[str],
                         new: list[tuple[str, str | None, dict[str, float]]]) -> None: ...  # (name, summary, {ref_id: score})
    def mark_clustered(self, board_id: str) -> None: ...
    # design.md
    def spec_saved_by_job(self, board_id: str, job_id: str) -> bool: ...
    def latest_spec(self, board_id: str, cluster_id: str | None) -> dict | None: ...  # version, markdown
    def save_spec(self, user_id: str, board_id: str, markdown: str, kind: str, sources: dict) -> int: ...

class SupabaseLibrary:  # implements Library
    def __init__(self, db: Supabase): ...
```

- `Worker.__init__(self, settings: Settings, library: Library, queue: JobQueue | None = None)`; `Worker.library` replaces `Worker.db`. `open_queue(settings, db)` is unchanged (the Supabase queue still takes the raw `db`).
- `spec.run_spec_job(settings, library: Library, user_id, board_id, params, job_id=None, progress=None)`, `spec.load_board(library, user_id, board_id, cluster_ids, scope=None) -> Board`, `spec.load_images(library, board) -> list[Image.Image]`, `spec.generate_sections(settings, library, board, route, progress=None)`. `spec.latest_spec` / `spec.save_version` become thin calls to the Library (keep the names; the 23505 retry moves into `SupabaseLibrary.save_spec`).

- [ ] **Step 1: Write the failing test** `tests/test_library.py::test_supabase_library_issues_the_same_queries` — wrap the fake Supabase used in `test_spec.py` in a recorder; call `load_board` and `Worker.cluster` through `SupabaseLibrary` and assert the recorded `(table, params)` list equals the one recorded from `HEAD` behaviour (store it as a literal in the test: the tables `boards, clusters, board_items, references, analyses` with today's `select=` strings, `user_id=eq.<uid>` on each).
- [ ] **Step 2: Run it** — `uv run --group dev pytest tests/test_library.py -v` → FAIL (`ModuleNotFoundError: worker.library`).
- [ ] **Step 3: Implement** `worker/library.py` by moving each query out of `jobs.py`/`spec.py` verbatim (same PostgREST params, same `owned_path` checks, `_parse_vec` applied inside `embeddings()`); replace the call sites. `__main__.serve` builds `Worker(settings, SupabaseLibrary(db), queue)`.
- [ ] **Step 4: Run the whole suite** — `uv run --group dev pytest` → 285 passed (284 + 1). Any existing test touching `Worker(settings, db, …)` is changed only to `Worker(settings, SupabaseLibrary(db), …)`.
- [ ] **Step 5: Commit** (after showing the diff) — `git commit -m "Library seam: job handlers read and write through one interface"`

---

### Task 2: Local schema (migration 3) + `LocalLibrary`

**Files:**
- Modify: `apps/worker/worker/store.py`, `apps/worker/worker/library.py`
- Test: `apps/worker/tests/test_local_library.py`; `tests/test_store_sync.py` (schema version read, not hard-coded, already)

**Interfaces:**
- Consumes: `Library` Protocol (Task 1).
- Produces:
  - Migration 3 (one string appended to `MIGRATIONS`):
    - `analyses (image_id text primary key references images(id) on delete cascade, model_version text not null, image_hash text, data text not null /* the full analysis row as JSON */, created_at text not null)`; index on `image_hash`, index on `model_version`.
    - `embeddings (image_id text primary key references images(id) on delete cascade, model_version text not null, image_embedding blob, text_embedding blob)` — float32 bytes.
    - `design_specs (id text primary key, board_id text not null references boards(id) on delete cascade, version integer not null, markdown text not null, kind text not null, sources text not null, created_at text not null, unique (board_id, version))`.
    - `clusters` rebuilt (SQLite can't alter a CHECK): adds `summary text`, `ai_name text`, `status in ('suggested','accepted','rejected')`; data copied.
    - `cluster_images` adds `score real not null default 0`.
    - `boards` adds `clustered_at text`; `images` adds `thumbnail_path text`.
  - `LocalStore` methods (each a single statement or one transaction): `save_analysis(image_id, row: dict)`, `analysis(image_id) -> dict | None`, `analyses(image_ids) -> dict[str, dict]`, `analysis_by_hash(image_hash, exclude_id) -> dict | None`, `fallback_analyses(model_version) -> list[str]`, `save_embedding(image_id, model_version, image: np.ndarray | None, text: np.ndarray | None)`, `embeddings(image_ids) -> list[dict]`, `set_cluster_status(cluster_id, status)`, `rename_cluster(cluster_id, name)` (sets `source='user'` semantics as on web: a renamed AI cluster becomes `accepted`), `replace_clusters(board_id, stale_ids, new)`, `mark_clustered(board_id)`, `save_spec(board_id, markdown, kind, sources) -> int`, `specs(board_id) -> list[dict]` (version, kind, created_at, cluster_id), `spec(board_id, version) -> dict`, `set_thumbnail(image_id, rel_path)`.
  - `LocalLibrary(store: LocalStore, events: Events | None = None)` implements `Library`; `LOCAL_USER = "local"`; `reference()` maps an image row to the reference shape (`type="image"`, `title=page_title`, `file_path=path`, `thumbnail_path=thumbnail_path or path`, `metadata={"measured": json.loads(measured) if measured else None, "altText": alt_text}`, `labels=[]`, `note=None`); `boards_of(id)` = `[image.board_id]`; `read_file` reads `store.home / path` (rejects any path that resolves outside `home`). After `save_analysis`, `replace_clusters`, `save_spec` it publishes `{"type": "analysis.saved" | "clusters.changed" | "spec.saved", "board_id", ...}` when `events` is set.

- [ ] **Step 1: Write failing tests** in `tests/test_local_library.py`:
  - `test_migration_3_from_v2_keeps_images_and_clusters` — build a v2 file with one board, image, accepted cluster; open with the new `LocalStore`; assert `store.version == 3`, the cluster keeps id/name/status, `cluster_images.score == 0`.
  - `test_reference_shape` — image with `measured` JSON and `alt_text` → `reference()` returns the keys listed above, `metadata["measured"]` a dict.
  - `test_read_file_refuses_path_outside_home` — `ref["file_path"] = "../secret"` → `read_file` returns `None`.
  - `test_embeddings_roundtrip_float32` — save `np.arange(512, dtype=np.float32)` → read back equal; `None` stays `None`.
  - `test_cached_analysis_by_hash_excludes_self`.
  - `test_replace_clusters_keeps_accepted_and_rejected` — accepted + rejected + suggested exist; `replace_clusters(stale=[suggested])` → accepted and rejected unchanged, new ones `status='suggested', source='ai'` with scores.
  - `test_save_spec_versions_per_board` — two saves → versions 1, 2; `spec_saved_by_job` true for the job id in `sources`.
  - `test_cluster_ignores_image_moved_mid_job` (Review Focus 1) — run `Worker(settings, LocalLibrary(store), queue).cluster(LOCAL_USER, board_a)` with a fake `similarity`/naming (as in `test_cluster.py`) where one member is moved to `board_b` between `board_reference_ids` and `replace_clusters` (patch `store.move_image` into the fake naming call) → no `cluster_images` row links a board-A cluster to the moved image.
- [ ] **Step 2: Run** `uv run --group dev pytest tests/test_local_library.py -v` → FAIL.
- [ ] **Step 3: Implement** migration 3 and the methods. `replace_clusters` filters members to images currently on the board inside its transaction (this is what makes Review Focus 1 hold).
- [ ] **Step 4: Run** the full suite → all pass.
- [ ] **Step 5: Commit** — `"Local store v3: analyses, embeddings, design.md versions; LocalLibrary"`

---

### Task 3: CLIP on ONNX + model download

**Files:**
- Create: `apps/worker/worker/models.py`, `apps/worker/tools/export_clip_onnx.py`
- Modify: `apps/worker/worker/embed.py`, `apps/worker/worker/config.py`, `apps/worker/worker/jobs.py` (`_style_calls`, embedding step accept `clip is None`), `apps/worker/.env.example`
- Test: `apps/worker/tests/test_embed_onnx.py`

**Interfaces:**
- Produces:
  - `config.Settings.clip_backend: Literal["torch", "onnx"]` — env `CLIP_BACKEND`, default `"torch"`, `"onnx"` when `load_settings(desktop=True)`. `Settings.clip_onnx_url: str` (`CLIP_ONNX_URL`, https only, same rule as Phase 9) and the pinned digests as module constants in `models.py`: `CLIP_FILES = {"image.onnx": "<sha256>", "text.onnx": "<sha256>", "tokenizer.json": "<sha256>"}` (filled from the export tool's output).
  - `models.ensure_clip(settings, home: Path, fetch=httpx) -> Path | None` — returns the folder when all files are present and verified; otherwise downloads missing files to `*.part`, verifies sha256, renames; a mismatch deletes the file and returns `None`; never raises (logs a warning). Runs in a background thread at app start; at most one download at a time.
  - `embed.OnnxClip(folder: Path)` with the same `.version` (`"ViT-B-32/openai-onnx-int8"`), `.image(img) -> np.ndarray`, `.text(str) -> np.ndarray` (L2-normalised, 512-d). Preprocessing: resize shortest side 224 bicubic, centre crop, CLIP mean/std; tokenizer from `tokenizer.json` via the `tokenizers` package (pulled in by onnxruntime? if not, add it to deps).
  - `embed.get_clip(settings) -> Clip | OnnxClip | None` — `None` when backend is onnx and the files aren't ready.
  - `Worker` handles `clip is None`: embeddings saved with both vectors `None` and `model_version="none"`; `_style_calls` scores from words only (`style_scores(images=[None…], texts=[None…], ...)`); `cluster()` keeps references with no vectors and uses `tag_similarity` for them (today it `continue`s them: change so `ids` includes them when `tags` is non-empty).
- `tools/export_clip_onnx.py` (dev only, needs torch): exports both encoders with `torch.onnx.export`, quantises with `onnxruntime.quantization.quantize_dynamic(QInt8)`, saves `tokenizer.json`, prints sha256 per file, and checks cosine ≥ 0.98 between torch and ONNX vectors on 10 fixture images and 10 strings.

- [ ] **Step 1: Write failing tests** `tests/test_embed_onnx.py`:
  - `test_ensure_clip_downloads_and_verifies` (fake transport serving 3 small files whose digests are patched into `CLIP_FILES`) → folder returned, no `.part` left.
  - `test_ensure_clip_bad_digest_deletes_and_returns_none`.
  - `test_ensure_clip_offline_returns_none_without_raising` (transport raises `ConnectError`).
  - `test_get_clip_none_until_ready` (backend onnx, empty folder).
  - `test_cluster_without_clip_uses_tags` — 6 analysed references, no vectors, two clear tag groups → `cluster()` creates 2 suggestions.
  - `test_onnx_matches_torch` — `@pytest.mark.skipif` the model folder `JUSTCREATE_CLIP_DIR` isn't set; cosine ≥ 0.98 on fixtures.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** as above; run the export tool once, upload the three files to the release location, paste digests into `CLIP_FILES`, set `CLIP_ONNX_URL` default.
- [ ] **Step 4: Run** full suite → pass (`test_onnx_matches_torch` run once locally with `JUSTCREATE_CLIP_DIR` set; note the result in PROGRESS).
- [ ] **Step 5: Commit** — `"CLIP on ONNX for the desktop app, downloaded on first use"`

---

### Task 4: Run the pipeline inside the desktop app

**Files:**
- Create: `apps/worker/worker/events.py`
- Modify: `apps/worker/worker/desktop.py`, `apps/worker/worker/sync.py`, `apps/worker/worker/config.py` (`MEASURE_FONTS` default 0 with `desktop=True`), `apps/worker/.env.example`
- Test: `apps/worker/tests/test_desktop_pipeline.py`

**Interfaces:**
- Consumes: `LocalLibrary` (Task 2), `get_clip`/`ensure_clip` (Task 3), `Worker` (Task 1).
- Produces:
  - `events.Events` (moved from `sync.py`; `sync.py` re-imports it so nothing else changes) with `publish` coalescing `job.updated` / `spec.partial` per (type, id) within `COALESCE_MS = 250`.
  - `events.EventQueue(inner: JobQueue, events: Events)` implements `JobQueue` by delegation; publishes `{"type": "job.updated", "job": {id, kind, status, board_id, reference_id, attempts, error}}` after `enqueue`, `claim`, `finish`, `retry`, and `{"type": "spec.partial", "board_id", "job_id", "markdown"}` on `progress` for `spec` jobs.
  - `SyncService._capture`: a newly created image (not a duplicate) → `queue.enqueue(LOCAL_USER, "analyze", reference_id=image["id"], priority=PRIORITY_NORMAL)`; `QueueFull` → image kept, warning logged (the hourly `requeue_fallbacks`-style sweep below picks it up).
  - `Worker.requeue_unanalysed(ids_without_analysis: Callable[[], list[str]]) -> int` — used only on desktop at start and hourly: enqueues `analyze` for images with no analysis row (covers QueueFull and images saved before this version).
  - `desktop.start_jobs(app, settings, library, queue, stop: threading.Event) -> None` — `settings.worker_concurrency` threads running `run_due` + the fallback/unanalysed sweeps, woken by a `threading.Event` set from `EventQueue.enqueue`; also starts `models.ensure_clip` in a thread. Called from `create_app`; `stop` set on shutdown.
  - App state exposed for Task 5: `app.state.library`, `app.state.queue` (the `EventQueue`), `app.state.events`, `app.state.wake`.

- [ ] **Step 1: Write failing tests** `tests/test_desktop_pipeline.py` (scratch `JUSTCREATE_HOME`, fake model as in `test_measure.py`, fake CLIP returning fixed vectors):
  - `test_capture_to_analysis_to_clusters` — post 4 captures via `SyncService.handle` → run `Worker.run_due()` until empty → 4 analyses, embeddings, ≥ 1 suggested cluster on the Inbox; events seen in order `image.saved`, `job.updated`, `analysis.saved`, `clusters.changed`.
  - `test_spec_job_streams_and_saves` — enqueue `spec` for the board → `spec.partial` events received, one `design_specs` row, `spec.saved` event.
  - `test_spec_job_reclaimed_after_restart_saves_once` (Review Focus 2) — claim a spec job, let it save its version, simulate crash before `finish` (raise in the fake `finish` once), reopen `SqliteQueue` on the same file with a clock past the lease → job reclaimed → still one version.
  - `test_pipeline_without_any_provider` (Review Focus 3) — no keys → analyses `model_version == vision.HEURISTIC_VERSION`, spec saved with `kind == "draft"`.
  - `test_duplicate_capture_enqueues_nothing`.
  - `test_measure_fonts_off_on_desktop` — `load_settings(require_supabase=False, desktop=True).measure_fonts is False` unless `MEASURE_FONTS=1`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** Thumbnails: `LocalLibrary.save_thumbnail` writes `library/thumbs/<image_id>.webp` atomically (reuse `LocalStore._write_file`) and calls `set_thumbnail`.
- [ ] **Step 4: Run** full suite → pass. Manual: `uv run python -m worker app` with a key in the keychain, save 4 images from the extension (Desktop target) → `app.log` shows analyze ×4 then cluster.
- [ ] **Step 5: Commit** — `"Desktop app runs analysis, clustering and design.md locally"`

---

### Task 5: Board API

**Files:**
- Create: `apps/worker/worker/board_api.py`
- Modify: `apps/worker/worker/ui.py` (export its guard dependencies: `local_only`, `signed_in`, `_json` as `require_ui(request)` and `read_json(request)`), `apps/worker/worker/desktop.py` (`board_api.mount(app)`)
- Test: `apps/worker/tests/test_board_api.py`

**Interfaces:**
- Consumes: `app.state.store / library / queue / events / wake` (Task 4).
- Produces: `board_api.mount(app) -> None`. All routes depend on `require_ui`; JSON in/out; errors `{"error": "<plain sentence>"}` with 400/404/409/413.

| Route | Body / query | Returns |
|---|---|---|
| `GET /api/state` | | `{version, provider_ready: bool, provider_hint: str|null, clip: "ready"|"downloading"|"unavailable", queue: counts}` |
| `GET /api/boards` | | `[{id, name, is_inbox, image_count, clustered_at}]` |
| `POST /api/boards` | `{name}` | board |
| `PATCH /api/boards/{id}` | `{name}` | board |
| `GET /api/boards/{id}/images` | `limit` ≤ 500 (default 200), `after` = sort_order | `{images: [{id, width, height, page_title, page_url, source_url, alt_text, styles, tags, caption, analysed: bool, sort_order}], next: float|null}` |
| `GET /api/images/{id}/thumb`, `/file` | | bytes with stored mime, `Cache-Control: private, max-age=31536000, immutable` (path is content-addressed) |
| `POST /api/images/{id}/move` | `{board_id, before_id?: str, after_id?: str}` | `{ok}`; sort_order = midpoint of neighbours; queues `cluster` (background) for both boards if they were clustered |
| `GET /api/boards/{id}/clusters` | | `[{id, name, summary, status, source, members: [image_id]}]` (rejected excluded) |
| `POST /api/clusters/{id}` | `{status: "accepted"|"rejected"}` or `{name}` | cluster |
| `POST /api/boards/{id}/recluster` | | `{job_id}` priority 10 |
| `POST /api/boards/{id}/spec` | `{cluster_id?, cluster_ids?, section?, fresh?}` | `{job_id}` priority 10; 409 if a spec job for the same board+scope is open |
| `GET /api/boards/{id}/specs` | | `[{version, kind, created_at, cluster_id}]` |
| `GET /api/boards/{id}/specs/{version}` | | `{version, markdown, kind, sources}`; `?download=1` → `text/markdown` attachment `design.md` |
| `GET /api/jobs` | `board_id?` | `{open: [...], failed: [...]}` |
| `POST /api/jobs/{id}/retry` | | `{result}` |
| `POST /api/boards/{id}/export` | `{zip: bool}` | `{path}` (to `~/Downloads` or `JUSTCREATE_HOME/exports`) |
| `GET /api/events` | | SSE: the `Events` stream (same events as `/events`, but cookie-auth'd for the page) |

- [ ] **Step 1: Write failing tests** `tests/test_board_api.py` (FastAPI `TestClient`, session via the existing code→cookie flow helper in `test_observability.py`):
  - `test_requires_session_and_ui_header` — no cookie → 401/403; foreign `Origin` → 403.
  - `test_board_crud_and_rename_validation` — empty name → `"Untitled"`; 200-char name cut to 120.
  - `test_images_paged` (Review Focus 5) — 450 images → pages of 200, 200, 50, `next` null at the end.
  - `test_thumb_served_with_cache_headers_and_never_outside_home`.
  - `test_move_between_and_reorder` — before/after neighbours → order correct; unknown board → 404.
  - `test_cluster_accept_reject_rename`.
  - `test_spec_enqueue_conflict_409`.
  - `test_spec_download_is_markdown_attachment`.
  - `test_state_reports_no_provider` — no keys → `provider_ready: false`, `provider_hint: "Add a key or sign in (Settings)"`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** Store calls run via `ui._thread` (don't block the event loop).
- [ ] **Step 4: Run** full suite → pass.
- [ ] **Step 5: Commit** — `"Board API for the desktop app"`

---

### Task 6: Board UI

**Files:**
- Create: `apps/worker/worker/ui_static/board.html`, `board.js`, `board.css`, `api.js`
- Modify: `apps/worker/worker/ui.py` (`GET /ui/` → board page; settings move to `/ui/settings`; open-session redirect goes to the board), `ui_static/index.html` + `app.js` (header link "Board"), `e2e/browser/package.json` (script), `.github/workflows/e2e*.yml` (add `board.mjs`), `e2e/README.md`
- Test: `e2e/browser/board.mjs`

**Interfaces:**
- Consumes: Task 5 routes only (no other server knowledge). `api.js` exports `get(path)`, `post(path, body)`, `patch(path, body)`, `events(onEvent) -> close()` (EventSource with backoff reconnect 1 s → 30 s), each adding `X-JustCreate-UI: 1`.
- Layout (one page, no router; hash `#board=<id>&spec=<version>` keeps state across reloads):
  - **Left rail:** boards list (Inbox first, counts), "New board", inline rename on double-click / Enter.
  - **Main:** image grid (CSS columns masonry, `<img loading="lazy" src="/api/images/{id}/thumb">`, infinite scroll via `next`). Unanalysed images show a quiet "Analysing…" chip. Click → side panel: larger image, page link (opens in system browser via `target="_blank" rel="noopener"`), caption, tags, styles, measured colours as swatches.
  - **Drag to organise:** HTML5 drag on cards; drop between cards reorders, drop on a board in the rail moves. Keyboard: card focused → `M` opens "Move to…" list, `Alt+↑/↓` reorders.
  - **Clusters strip** above the grid: chips with name + count; click filters the grid; per chip Accept ✓ / Reject ✕ / rename; "Re-cluster" button.
  - **design.md drawer** (right): "Generate design.md" (whole board, or the selected clusters), live text while `spec.partial` events arrive (render markdown as preformatted text with headings bolded — no HTML injection: build DOM with `textContent` only), version picker, Copy, Download, "Regenerate section" menu.
  - **Jobs panel** (footer, collapsible): open jobs with kind + state, failed jobs with error and Retry.
  - **Banners:** `provider_ready=false` → "Add a key or sign in (Settings)" linking to `/ui/settings`; `clip` downloading → "Getting the image model ready (once)"; event stream lost → "Reconnecting…".
  - Copy is plain and short; follow the user-facing design rules the web app uses (consult the `impeccable` skill for the visual pass before finishing this task).

- [ ] **Step 1: Write the failing browser test** `e2e/browser/board.mjs` (pattern of `capture.mjs`): start `python -m worker app` with a scratch `JUSTCREATE_HOME`, `DESKTOP_PORT` fixed, fake model env from `e2e/mock_hf.py`; open the session via `python -m worker settings`-style code; then assert:
  1. Inbox listed; 4 images posted to `/sync` appear in the grid without reload.
  2. "Analysing…" chips disappear; a cluster chip appears.
  3. Drag card 4 before card 1 → order persists after reload.
  4. New board "Landing" → drag a card onto it → Inbox count 3, Landing 1.
  5. Generate design.md → drawer text grows at least twice before "Saved v1"; Download gives a `.md` file starting with `# `.
  6. Reject a cluster → chip gone after reload.
  7. Failed job (mock endpoint returns 500 for one image, no fallback key) appears with Retry; Retry → re-queued.
  8. No provider: restart app with no keys → banner "Add a key or sign in (Settings)" (Review Focus 3).
  9. 300 images posted in a burst → grid shows them, page stays responsive (event count received ≤ 300 + coalesced) (Review Focus 5).
  10. Keyboard: focus a card, `M`, choose Landing → moved.
- [ ] **Step 2: Run** `node e2e/browser/board.mjs` → FAIL (no board page).
- [ ] **Step 3: Implement** the four static files and the `ui.py` route changes. No inline scripts or styles (CSP).
- [ ] **Step 4: Run** `node e2e/browser/board.mjs` → all checks pass; `uv run --group dev pytest` still passes (`test_observability.py` updated only for the `/ui/settings` path).
- [ ] **Step 5: Commit** — `"Board UI: grid, boards, drag to organise, clusters, design.md, jobs"`

---

### Task 7: Native window + tray

**Files:**
- Create: `apps/worker/worker/window.py`
- Modify: `apps/worker/worker/desktop.py`, `apps/worker/worker/ui.py` (`open_in_browser` → `open_ui(info, prefer_window=True)`), `apps/worker/pyproject.toml` (`pywebview>=5`, `pystray>=0.19`)
- Test: `apps/worker/tests/test_window.py`

**Interfaces:**
- Produces:
  - `window.available() -> bool` — pywebview importable and (Windows) WebView2 runtime present (registry key `HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}` or its HKCU twin, value `pv` not `0.0.0.0`).
  - `window.run(url: str, on_quit: Callable[[], None]) -> None` — main thread: pywebview window titled "JustCreate", 1280×820, min 900×600; closing the window hides it (app keeps running for captures); tray menu Open board / Settings / Quit (Quit calls `on_quit`, which stops uvicorn and the job threads).
  - `desktop.main`: uvicorn moves to a background thread; main thread runs `window.run` when `available()` and not `--background`, else the tray alone (`--background`) or the browser (no WebView2). A second launch tells the first to show its window (`POST /ui/show` with app.json's token) instead of opening a browser tab.
- [ ] **Step 1: Write failing tests** `tests/test_window.py`: `test_available_false_without_webview2` (fake registry), `test_second_launch_asks_first_to_show` (fake running app records `/ui/show`), `test_quit_stops_server_and_jobs` (fake window calls `on_quit` → stop event set, server `should_exit` true).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** suite → pass. Manual on Windows: start, close window (captures still saved), tray Open, Quit (app.json removed).
- [ ] **Step 5: Commit** — `"Desktop app opens in its own window, with a tray icon"`

---

### Task 8: Packaging + release check

**Files:**
- Modify: `apps/worker/packaging/justcreate.spec`, `apps/worker/pyproject.toml`, `.github/workflows/release.yml` (bundle size + smoke), `e2e/installed_smoke.py`, `docs/PROGRESS.md`, `apps/worker/.env.example`
- Test: `e2e/installed_smoke.py`

**Interfaces:**
- `EXCLUDES` becomes `["torch", "torchvision", "open_clip", "rapidocr", "cv2", "tkinter", "matplotlib", "pytest", "IPython"]` (numpy, sklearn, scipy, onnxruntime, anthropic, groq, google now bundled); `HIDDEN` adds `collect_submodules("webview")`, `collect_submodules("pystray")`, `collect_submodules("sklearn.cluster")`.
- `installed_smoke.py` gains: after install, post one capture to `/sync` with the token from app.json, wait ≤ 60 s for `GET /api/boards/<inbox>/images` to show `analysed: true` (fallback analysis, no keys on the runner), then uninstall.
- Release workflow fails if the Windows installer is > 250 MB.

- [ ] **Step 1: Extend** `e2e/installed_smoke.py` with the capture → analysed check; run it against the current installer → FAIL (no analysis in the bundle).
- [ ] **Step 2: Update** spec + deps; build locally with `packaging/windows/build.ps1` (no signing).
- [ ] **Step 3: Run** the smoke against the new build → PASS; record installer size and cold-start time in PROGRESS.
- [ ] **Step 4: Update PROGRESS.md** (new entry "Desktop app — local pipeline + Board UI", what was tested, what needs the user: uploading the ONNX files, macOS run) and `.env.example` (`CLIP_BACKEND`, `CLIP_ONNX_URL`, `MEASURE_FONTS` desktop default).
- [ ] **Step 5: Commit** — `"Bundle the local AI pipeline and window in the installer"`

---

## Not in this plan

- Deleting images or boards from the UI (the spec doesn't ask; add after first use if wanted).
- The tldraw free-form canvas from the web app; cross-device sync (D5 = one device).
- Local vision model for per-image analysis (D6 = online provider).
- macOS build verification (no Mac available; the release workflow builds it).
