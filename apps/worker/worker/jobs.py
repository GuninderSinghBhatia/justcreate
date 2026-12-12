"""Job handlers: `analyze` (palette + vision tags + CLIP embeddings + thumbnail), `cluster`, `spec`."""

from __future__ import annotations

import hashlib
import io
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import numpy as np
from PIL import Image

from . import logs, measure, metrics, reliability, vision
from .cluster import filter_known, similarity, style_groups, suggest_from_similarity
from .config import Settings
from .db import Supabase, in_list, owned_path
from .embed import get_clip
from .naming import name_clusters
from .palette import extract_palette
from .queue import PRIORITY_BACKGROUND, PRIORITY_NORMAL, JobQueue, QueueFull, open_queue
from .spec import run_spec_job
from .styles import BY_KEY, assign, style_scores, style_text_matrix, word_scores

log = logging.getLogger(__name__)

THUMB_MAX = 640
THUMB_SKIP_BYTES = 150_000  # files this small are already fine as card images
FIRST_CLUSTER_AT = 6  # a board gets its first clustering once this many references are analysed
_style_matrix: tuple[str, np.ndarray] | None = None  # (CLIP version, style prompt embeddings), built once
PROGRESS_SECONDS = 1.5  # a streaming design.md is written to its job row at most this often
HEARTBEAT_SECONDS = 120  # a running job touches its row this often; the queue reclaims rows quiet for 10 min
REQUEUE_BACKOFF = timedelta(days=1)  # a fallback-tagged reference gets another analysis at most this often
Image.MAX_IMAGE_PIXELS = 60_000_000  # bigger images (≈ 8000×7500) raise on decode instead of exhausting memory


class Defer(Exception):
    """Job can't run yet (e.g. clustering while analyses are pending); retry later."""

    def __init__(self, reason: str, seconds: int = 30):
        super().__init__(reason)
        self.seconds = seconds


class Worker:
    def __init__(self, settings: Settings, db: Supabase, queue: JobQueue | None = None):
        self.settings = settings
        self.db = db
        self.queue = queue or open_queue(settings, db)

    # ---------- loop ----------

    def run_due(self) -> int:
        """Runs due jobs until none are left, WORKER_CONCURRENCY at a time (highest priority
        first). Returns how many ran. Each runner claims one job at a time: a claimed job that
        waits behind others would look abandoned to the queue."""
        n = max(1, self.settings.worker_concurrency)
        if n == 1:
            return self._run_until_empty()
        counts: list[int] = []
        runners = [threading.Thread(target=lambda: counts.append(self._run_until_empty()), name=f"job-runner-{i}")
                   for i in range(n)]
        for t in runners:
            t.start()
        for t in runners:
            t.join()
        return sum(counts)

    def _run_until_empty(self) -> int:
        ran = 0
        while True:
            try:
                job = self.queue.claim()
            except Exception:  # noqa: BLE001 - the queue is unreachable: try again on the next sweep
                log.exception("claiming a job failed")
                return ran
            if job is None:
                return ran
            self._run(job)
            ran += 1

    def drain(self, linger: float = 300, poll: float = 5, sleep=time.sleep) -> int:
        """For a worker that runs only when woken (Modal): runs due jobs, and while a pending job
        (a retry, a deferred cluster) is due within `linger` seconds, keeps claiming every `poll`
        seconds, so it and any job queued meanwhile run now. Returns how many ran."""
        ran = 0
        while True:
            ran += self.run_due()
            nxt = self.queue.next_due_at()
            if nxt is None or (nxt - datetime.now(timezone.utc)).total_seconds() > linger:
                return ran
            sleep(poll)

    def _finish(self, job: dict, values: dict) -> None:
        """Records a job's outcome, only while the row is still this run's: if the job was reclaimed
        meanwhile (it looked abandoned), the newer run owns the row. Clears the partial output it
        showed (only if it wrote one: a database without migration 0010 still records outcomes)."""
        if job.get("_partial"):
            values = {**values, "partial": None}
        self.queue.finish(job, values)

    def _progress(self, job: dict, clock=time.monotonic):
        """A callback that writes the job's output so far, at most every PROGRESS_SECONDS."""
        last = [float("-inf")]

        def report(partial: str) -> None:
            now = clock()
            if now - last[0] < PROGRESS_SECONDS:
                return
            last[0] = now
            try:
                self.queue.progress(job, partial)
                job["_partial"] = True
            except Exception as err:  # noqa: BLE001 - progress is a nicety: the job carries on
                log.warning("progress for job %s not saved: %s", job["id"], str(err)[:200])

        return report

    def _run(self, job: dict) -> None:
        stop = threading.Event()

        def heartbeat() -> None:
            while not stop.wait(HEARTBEAT_SECONDS):
                try:
                    self.queue.touch(job)
                except Exception:  # noqa: BLE001 - a missed beat only risks a duplicate run
                    log.warning("heartbeat for job %s failed", job["id"])

        beat = threading.Thread(target=heartbeat, daemon=True)
        beat.start()
        try:
            # LLM idempotency keys stable across this job's attempts; every log line carries the job id.
            with reliability.job(job["id"]), logs.request(job["id"]):
                self._run_once(job)
        finally:
            stop.set()

    def _run_once(self, job: dict) -> None:
        started = time.monotonic()
        try:
            if job["kind"] == "analyze":
                self.analyze(job["user_id"], job["reference_id"])
            elif job["kind"] == "cluster":
                self.cluster(job["user_id"], job["board_id"])
            elif job["kind"] == "spec":
                self._wait_for_analyses(job["board_id"])
                run_spec_job(self.settings, self.db, job["user_id"], job["board_id"], job.get("params") or {}, job["id"],
                             progress=self._progress(job))
            self._finish(job, {"status": "done", "error": None})
            metrics.job_done(job["kind"], True, time.monotonic() - started)
            log.info("job %s %s done", job["kind"], job["id"])
        except Defer as wait:
            # Not a failure: put it back without using up an attempt.
            self._finish(job, {
                "status": "pending",
                "attempts": max(0, job["attempts"] - 1),
                "run_after": (datetime.now(timezone.utc) + timedelta(seconds=wait.seconds)).isoformat(),
            })
            log.info("job %s %s deferred: %s", job["kind"], job["id"], wait)
        except Exception as err:  # noqa: BLE001 - one bad job must not stop the worker
            metrics.job_done(job["kind"], False, time.monotonic() - started)
            final = job["attempts"] >= self.settings.max_attempts
            if final:  # dead letter: not claimed again until someone retries it (`python -m worker retry`)
                log.exception("job %s %s failed for good after %d attempts", job["kind"], job["id"], job["attempts"])
            else:
                log.exception("job %s %s failed (attempt %d of %d)", job["kind"], job["id"], job["attempts"], self.settings.max_attempts)
            retry_at = datetime.now(timezone.utc) + timedelta(minutes=2 ** job["attempts"])
            self._finish(job, {
                "status": "failed" if final else "pending",
                "error": str(err)[:1000],
                "run_after": retry_at.isoformat(),
            })

    # ---------- analyze ----------

    def analyze(self, user_id: str, reference_id: str) -> None:
        rows = self.db.select("references", {"id": f"eq.{reference_id}", "user_id": f"eq.{user_id}", "select": "*"})
        if not rows:
            return  # deleted since the job was queued
        ref = rows[0]
        meta = ref.get("metadata") or {}

        image = None
        image_hash = None
        raw = None
        # Paths in the row are user-writable: only this user's own files are read with the secret key.
        path = owned_path(ref.get("thumbnail_path"), user_id) or owned_path(ref.get("file_path"), user_id)
        if path:
            raw = self.db.download(path)
            image_hash = hashlib.sha256(raw).hexdigest()
            image = _open(raw)

        context = {
            "type": ref["type"],
            "title": ref.get("title"),
            "host": urlparse(ref.get("source_url") or ref.get("page_url") or "").hostname,
            "note": ref.get("note"),
            "text": meta.get("text"),
            "channel": meta.get("channel"),
            "author": meta.get("author"),
        }

        cached = self._cached_analysis(user_id, image_hash, reference_id) if image_hash else None
        if cached:
            analysis_row = {**cached, "reference_id": reference_id}
            # The same picture saved from a page this time: the page's exact values beat the old guesses.
            if (dom := measure.from_dom(meta.get("measured"))) is not None:
                analysis_row["observed"] = {**(cached.get("observed") or {}), "measured": dom.model_dump()}
        else:
            # Measured by code before the model call: the model is given these values to copy.
            measured = measure.measure(self._measure_image(ref, user_id, image, meta), meta.get("measured"),
                                       fonts=self.settings.measure_fonts)
            palette = extract_palette(image) if image is not None else []
            if not palette and measured is not None:
                palette = [s.hex for s in measured.palette[:8]]
            context["palette"] = palette
            context["measured"] = measured
            result, model_version = None, self.settings.analysis_model_name
            if self.settings.provider:
                try:
                    result = vision.analyze_with_llm(self.settings, image, context)
                except Exception as err:  # noqa: BLE001 - quota/outage must not stall embeddings + clustering
                    log.warning("LLM analysis failed for %s, using fallback tags (reanalyze later): %s", reference_id, str(err)[:200])
            if result is None:
                result, model_version = vision.analyze_heuristic(palette, context), vision.HEURISTIC_VERSION
            analysis_row = {
                "reference_id": reference_id,
                "user_id": user_id,
                "model_version": model_version,
                "caption": result.caption,
                "summary": result.summary,
                "tags": _clean(result.style_tags),
                "mood": _clean(result.mood),
                "palette": palette,
                "colors": result.observed.colors,
                # Fonts the page really rendered come first: those are names, not guesses.
                "fonts": list(dict.fromkeys(measure.font_families(measured) + result.inferred.font_guesses)),
                "layout_notes": result.observed.layout,
                "components": _clean(result.observed.components),
                "effects": _clean(result.observed.effects),
                "observed": {**result.observed.model_dump(),
                             **({"measured": measured.model_dump()} if measured is not None else {})},
                "inferred": result.inferred.model_dump(),
                "raw": result.model_dump(),
                "image_hash": image_hash,
            }
        before = self.db.select("analyses", {"reference_id": f"eq.{reference_id}", "select": "model_version"})
        self.db.insert("analyses", analysis_row, upsert_on="reference_id")
        upgraded = bool(before) and _fallback(before[0]) and not _fallback(analysis_row)

        clip = get_clip(self.settings)
        text = " ".join(filter(None, [analysis_row.get("caption"), ", ".join(analysis_row.get("tags") or []),
                                      ", ".join(analysis_row.get("mood") or [])]))
        self.db.insert("embeddings", {
            "reference_id": reference_id,
            "user_id": user_id,
            "model_version": clip.version,
            "image_embedding": _vec(clip.image(image)) if image is not None else None,
            "text_embedding": _vec(clip.text(text)) if text else None,
        }, upsert_on="reference_id")

        if image is not None and raw is not None and ref.get("thumbnail_path") == ref.get("file_path"):
            self._make_thumbnail(ref, image, len(raw))
        self._maybe_queue_cluster(user_id, reference_id, recluster=upgraded)

    def _measure_image(self, ref: dict, user_id: str, image: Image.Image | None, meta: dict) -> Image.Image | None:
        """The picture to measure: the original file, not the card thumbnail (a lossy 640 px WebP
        blurs exact colours and small text). Not needed when the page's DOM values came with it."""
        if measure.from_dom(meta.get("measured")) is not None:
            return image
        original = owned_path(ref.get("file_path"), user_id)
        if not original or original == owned_path(ref.get("thumbnail_path"), user_id):
            return image
        try:
            return _open(self.db.download(original)) or image
        except Exception as err:  # noqa: BLE001 - the thumbnail still gives usable colours
            log.warning("original of %s not read for measuring: %s", ref["id"], str(err)[:200])
            return image

    def _cached_analysis(self, user_id: str, image_hash: str, reference_id: str) -> dict | None:
        """Same image saved twice → reuse its analysis instead of paying for another LLM call."""
        rows = self.db.select("analyses", {
            "user_id": f"eq.{user_id}", "image_hash": f"eq.{image_hash}",
            "reference_id": f"neq.{reference_id}", "select": "*", "limit": "1",
        })
        if not rows:
            return None
        row = rows[0]
        row.pop("created_at", None)
        return row

    def _make_thumbnail(self, ref: dict, image: Image.Image, size: int) -> None:
        """Card-sized webp for large files, so boards with hundreds of cards stay light."""
        if size < THUMB_SKIP_BYTES and max(image.size) <= THUMB_MAX * 2:
            return
        thumb = image.convert("RGB")
        thumb.thumbnail((THUMB_MAX, THUMB_MAX * 3))
        buf = io.BytesIO()
        thumb.save(buf, format="WEBP", quality=82)
        path = f"{ref['user_id']}/thumb-{ref['id']}.webp"
        self.db.upload(path, buf.getvalue(), "image/webp")
        self.db.update("references", {"id": f"eq.{ref['id']}"}, {"thumbnail_path": path})

    def _maybe_queue_cluster(self, user_id: str, reference_id: str, recluster: bool = False) -> None:
        """A board's first clustering once enough references are analysed; with `recluster`, again on
        boards already clustered (a fallback analysis was replaced by a real one)."""
        boards = self.db.select("board_items", {"reference_id": f"eq.{reference_id}", "select": "board_id"})
        for b in boards:
            board = self.db.select("boards", {"id": f"eq.{b['board_id']}", "select": "clustered_at"})
            if not board:
                continue
            if board[0]["clustered_at"]:
                if recluster:
                    self._queue_cluster(user_id, b["board_id"], PRIORITY_BACKGROUND)
                continue
            members = [i["reference_id"] for i in self.db.select("board_items", {"board_id": f"eq.{b['board_id']}", "select": "reference_id"})]
            analysed = self.db.select("embeddings", {"reference_id": in_list(members), "select": "reference_id"})
            if len(analysed) >= FIRST_CLUSTER_AT:
                self._queue_cluster(user_id, b["board_id"], PRIORITY_NORMAL)

    def _queue_cluster(self, user_id: str, board_id: str, priority: int) -> None:
        try:
            self.queue.enqueue(user_id, "cluster", board_id=board_id, priority=priority)  # already queued: no-op
        except QueueFull:
            # The next analysis on this board asks again; so does the board's auto re-cluster.
            log.warning("queue full: clustering board %s not queued", board_id)

    def requeue_fallbacks(self) -> int:
        """Re-queues analysis for references that only got fallback tags (quota hit, outage), when a
        model is configured. Runs from the worker loop now and then; returns how many were queued."""
        if not self.settings.provider:
            return 0
        queued = 0
        if not self.queue.accepting(PRIORITY_BACKGROUND):
            log.info("queue full: fallback-tagged references wait for the next sweep")
            return 0
        # Each reference at most once a day: some never get past the model (it always fails on them),
        # and every try costs quota.
        since = (datetime.now(timezone.utc) - REQUEUE_BACKOFF).isoformat()
        tried = self.queue.queued_since("analyze", since)
        for row in self.db.select("analyses", {"model_version": f"eq.{vision.HEURISTIC_VERSION}", "select": "reference_id,user_id"}):
            if row["reference_id"] in tried:
                continue
            try:
                if self.queue.enqueue(row["user_id"], "analyze", reference_id=row["reference_id"],
                                      priority=PRIORITY_BACKGROUND) == "queued":
                    queued += 1
            except QueueFull:
                break  # the rest wait for the next sweep
        return queued

    def _wait_for_analyses(self, board_id: str, ids: list[str] | None = None) -> None:
        """Clustering and specs need every reference analysed: defer while analyses are pending."""
        if ids is None:
            ids = [i["reference_id"] for i in self.db.select("board_items", {"board_id": f"eq.{board_id}", "select": "reference_id"})]
        if ids and self.queue.has_open("analyze", ids):
            raise Defer("references on this board are still being analysed", seconds=30)

    # ---------- cluster ----------

    def cluster(self, user_id: str, board_id: str) -> None:
        items = self.db.select("board_items", {"board_id": f"eq.{board_id}", "user_id": f"eq.{user_id}", "select": "reference_id"})
        ids_on_board = [i["reference_id"] for i in items]
        if not ids_on_board:
            return
        self._wait_for_analyses(board_id, ids_on_board)
        emb = self.db.select("embeddings", {"reference_id": in_list(ids_on_board), "user_id": f"eq.{user_id}", "select": "reference_id,image_embedding,text_embedding"})
        ana = {a["reference_id"]: a for a in self.db.select("analyses", {
            "reference_id": in_list(ids_on_board), "user_id": f"eq.{user_id}",
            "select": "reference_id,tags,mood,components,effects,caption,model_version,inferred,picked:raw->design_styles"})}

        ids, images, texts = [], [], []
        for e in emb:
            img, txt = _parse_vec(e["image_embedding"]), _parse_vec(e["text_embedding"])
            if img is None and txt is None:
                continue
            ids.append(e["reference_id"])
            images.append(img)
            # Fallback analyses (no model) carry generic tags: those would group references by the
            # gap in their data, so they are compared on the picture alone.
            texts.append(None if _fallback(ana.get(e["reference_id"])) else txt)
        tags = {r: [] if _fallback(ana.get(r)) else (ana[r].get("tags") or []) + (ana[r].get("mood") or []) for r in ids}
        sim_tags = [tags[r] + ([] if _fallback(ana.get(r)) else ana[r].get("components") or []) for r in ids]

        existing = self.db.select("clusters", {"board_id": f"eq.{board_id}", "select": "id,name,status,source,cluster_members(reference_id)"})
        members_of = lambda c: {m["reference_id"] for m in c["cluster_members"]}  # noqa: E731
        rejected = [members_of(c) for c in existing if c["status"] == "rejected"]
        protected = [members_of(c) for c in existing if c["status"] == "accepted" or c["source"] == "user"]

        # 1. By named design style (ASCII Art, Neo-Brutalism, …): each reference's styles are scored
        #    and saved with its analysis; a style shared by 2+ references is a cluster.
        calls = self._style_calls(ids, images, texts, ana)
        self._save_styles(ids, calls, ana)
        stale = [c["id"] for c in existing if c["status"] == "suggested" and c["source"] == "ai"]
        keep_names = {c["name"].lower() for c in existing if c["id"] not in stale}
        groups = [g for g in style_groups(ids, calls) if BY_KEY[g.style].name.lower() not in keep_names]
        kept = {id(s) for s in filter_known([g.suggestion for g in groups], rejected, protected)}
        named = [(g.suggestion, BY_KEY[g.style].name, _style_summary(g.style)) for g in groups if id(g.suggestion) in kept]

        # 2. What no style covers: grouped by look, as before, and named by the model.
        covered = {r for g in groups for r in g.suggestion.members}
        rest = [i for i, r in enumerate(ids) if r not in covered]
        leftover = []
        if len(rest) >= 4:
            sim = similarity(images, texts, sim_tags)[np.ix_(rest, rest)]
            leftover = filter_known(suggest_from_similarity([ids[i] for i in rest], sim, tags), rejected, protected)
        names = name_clusters(self.settings, [
            {"tags": [tags.get(r, []) for r in s.members], "captions": [ana.get(r, {}).get("caption") for r in s.members]}
            for s in leftover
        ], [c["name"] for c in existing if c["id"] not in stale] + [n for _, n, _ in named])
        named += [(s, name, summary) for s, (name, summary) in zip(leftover, names)]
        suggestions = [s for s, _, _ in named]

        # Replace only previous *suggestions*; accepted, user-made and rejected clusters stay.
        if stale:
            self.db.delete("clusters", {"id": in_list(stale)})

        for s, name, summary in named:
            created = self.db.insert("clusters", {
                "board_id": board_id, "user_id": user_id, "name": name, "ai_name": name,
                "summary": summary, "status": "suggested", "source": "ai",
            })[0]
            self.db.insert("cluster_members", [
                {"cluster_id": created["id"], "reference_id": r, "user_id": user_id, "score": round(score, 4)}
                for r, score in s.members.items()
            ])
        self.db.update("boards", {"id": f"eq.{board_id}"}, {"clustered_at": _now()})
        log.info("board %s: %d references → %d suggestions (%d by style)", board_id, len(ids), len(suggestions), len(named) - len(leftover))

    def _style_calls(self, ids: list[str], images: list, texts: list, ana: dict) -> list[list[tuple[str, float]]]:
        """Each reference's confident design styles (styles.py), best first, as (key, score)."""
        global _style_matrix
        clip = get_clip(self.settings)
        if _style_matrix is None or _style_matrix[0] != clip.version:
            _style_matrix = (clip.version, style_text_matrix(clip.text))
        words, picked = [], []
        for r in ids:
            a = ana.get(r)
            real = not _fallback(a)
            words.append(" ".join([*(a.get("tags") or []), *(a.get("mood") or []), *(a.get("effects") or []), a.get("caption") or ""]) if real else "")
            picked.append([p for p in (a.get("picked") or []) if isinstance(p, str)] if real else [])
        scores = style_scores(images, texts, word_scores(words, picked), _style_matrix[1])
        return [[(c.key, c.score) for c in calls] for calls in assign(scores)]

    def _save_styles(self, ids: list[str], calls: list[list[tuple[str, float]]], ana: dict) -> None:
        """Stores each reference's styles in its analysis (`inferred.styles`), for the reference
        panel, the grid and design.md. Writes only what changed."""
        for r, picks in zip(ids, calls):
            a = ana.get(r)
            if not a:
                continue
            styles = [{"key": k, "name": BY_KEY[k].name, "score": round(s, 3)} for k, s in picks]
            inferred = a.get("inferred") or {}
            if inferred.get("styles") != styles:
                self.db.update("analyses", {"reference_id": f"eq.{r}"}, {"inferred": {**inferred, "styles": styles}})


def _open(raw: bytes) -> Image.Image | None:
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
        return img
    except Exception:  # noqa: BLE001 - SVG and other non-raster files
        return None


def _fallback(analysis: dict | None) -> bool:
    """Tags from palette and metadata only (no model ran): too generic to cluster on."""
    return not analysis or analysis.get("model_version") == vision.HEURISTIC_VERSION


def _clean(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v.strip().lower() for v in values if v and v.strip()))[:15]


def _vec(v: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v.tolist()) + "]"


def _parse_vec(v) -> np.ndarray | None:
    if v is None:
        return None
    if isinstance(v, str):
        v = [float(x) for x in v.strip("[]").split(",")]
    return np.asarray(v, dtype=np.float32)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _style_summary(key: str) -> str:
    look = BY_KEY[key].look
    return look[0].upper() + look[1:] + "."
