"""Job handlers: `analyze` (palette + vision tags + CLIP embeddings + thumbnail), `cluster`, `spec`,
and `design` (one image's DESIGN.md from the fine-tuned per-image model: worker/design.py).

`db` is the Supabase client online, or worker.localdb.LocalDB in the desktop app: same calls."""

from __future__ import annotations

import hashlib
import io
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlparse

import numpy as np
from PIL import Image

from . import chatgpt_plan, design, generation, logs, measure, metrics, network, refine, reliability, vision
from .cluster import (
    LEGACY_WEIGHTS,
    SIM_WEIGHTS,
    Suggestion,
    blend,
    filter_known,
    fit_weights,
    pair_labels,
    pair_rows,
    part_similarities,
    style_groups,
    suggest_from_similarity,
)
from .config import Settings
from .db import Supabase, in_list, owned_path
from .embed import get_clip, get_structure
from .features import design_features, layout_metrics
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
REFRESH_MAX = 300  # references re-embedded / re-measured per clustering run (the rest wait for the next)
LEARN_BOARDS = 20  # other boards whose decisions are read when this board has too few to fit the blend
LEARN_REFS = 200  # decided references read per other board
REQUEUE_BACKOFF = timedelta(days=1)  # a fallback-tagged reference gets another analysis at most this often
Image.MAX_IMAGE_PIXELS = 60_000_000  # bigger images (≈ 8000×7500) raise on decode instead of exhausting memory


@dataclass
class ClusterPlan:
    """What a clustering run would write: (suggestion, name, summary) per new cluster, and the
    suggested AI clusters it replaces. `weights`: the blend used (learned or default)."""
    ids: list[str]
    named: list[tuple[Suggestion, str, str | None]]
    stale: list[str]
    by_style: int
    weights: dict[str, float]
    edits: list[str] = field(default_factory=list)


class Defer(Exception):
    """Job can't run yet (e.g. clustering while analyses are pending); retry later."""

    def __init__(self, reason: str, seconds: int = 30):
        super().__init__(reason)
        self.seconds = seconds


class Worker:
    def __init__(self, settings: Settings, db: Supabase, queue: JobQueue | None = None,
                 on_event: Callable[[dict], None] | None = None):
        self.settings = settings
        self.db = db
        self.queue = queue or open_queue(settings, db)
        self.on_event = on_event  # the desktop app's live board: {"type": "job.finished", ...}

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

    def _announce(self, job: dict, status: str) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event({"type": "job.finished", "kind": job["kind"], "status": status,
                           "board_id": job.get("board_id"), "reference_id": job.get("reference_id")})
        except Exception:  # noqa: BLE001 - the live view is a nicety
            log.warning("job event for %s not sent", job["id"])

    def _need_network(self, task: str) -> None:
        """The desktop app (local store) waits for the network instead of writing a draft or failing
        when a model call can't go out: capture, measure and clustering need none."""
        if self.settings.local_store and not network.online(self.settings, task):
            raise Defer(network.WAITING, network.WAIT_SECONDS)

    def _run_once(self, job: dict) -> None:
        started = time.monotonic()
        try:
            params = job.get("params") or {}
            personal = params.get("spec_provider") if job["kind"] in ("spec", "design") and self.settings.local_store else None
            if personal == "chatgpt":
                if not network.reachable("api.openai.com", 443):
                    raise Defer(network.WAITING, network.WAIT_SECONDS)
            elif personal == "anthropic":
                if not network.reachable("api.anthropic.com", 443):
                    raise Defer(network.WAITING, network.WAIT_SECONDS)
            elif not personal and job["kind"] in ("spec", "design"):
                self._need_network(job["kind"])
            if job["kind"] == "analyze":
                self.analyze(job["user_id"], job["reference_id"])
                if self.settings.auto_design:
                    try:
                        self.queue.enqueue(job["user_id"], "design", reference_id=job["reference_id"],
                                           priority=PRIORITY_BACKGROUND)
                    except QueueFull:
                        log.warning("queue full: DESIGN.md for %s not queued", job["reference_id"])
            elif job["kind"] == "cluster":
                self.cluster(job["user_id"], job["board_id"])
            elif job["kind"] == "spec":
                self._wait_for_analyses(job["board_id"])
                run_spec_job(self.settings, self.db, job["user_id"], job["board_id"], job.get("params") or {}, job["id"],
                             progress=self._progress(job))
            elif job["kind"] == "design":
                self.design(job["user_id"], job["reference_id"], job.get("params") or {}, progress=self._progress(job))
            self._finish(job, {"status": "done", "error": None})
            self._announce(job, "done")
            metrics.job_done(job["kind"], True, time.monotonic() - started)
            log.info("job %s %s done", job["kind"], job["id"])
        except Defer as wait:
            # Not a failure: put it back without using up an attempt.
            values = {
                "status": "pending",
                "attempts": max(0, job["attempts"] - 1),
                "run_after": (datetime.now(timezone.utc) + timedelta(seconds=wait.seconds)).isoformat(),
            }
            if str(wait) == network.WAITING:
                values["error"] = network.WAITING  # the job panel says why it waits
            self._finish(job, values)
            self._announce(job, "pending")
            log.info("job %s %s deferred: %s", job["kind"], job["id"], wait)
        except Exception as err:  # noqa: BLE001 - one bad job must not stop the worker
            metrics.job_done(job["kind"], False, time.monotonic() - started)
            final = isinstance(err, chatgpt_plan.PlanError) or job["attempts"] >= self.settings.max_attempts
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
            self._announce(job, "failed" if final else "pending")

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
            measure_image = self._measure_image(ref, user_id, image, meta)
            measured = measure.measure(measure_image, meta.get("measured"), fonts=self.settings.measure_fonts)
            layout = _layout(measure_image or image, measured.colors.get("canvas") if measured is not None else None)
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
                             **({"measured": measured.model_dump()} if measured is not None else {}),
                             **({"layout_metrics": layout} if layout is not None else {})},
                "inferred": result.inferred.model_dump(),
                "raw": result.model_dump(),
                "image_hash": image_hash,
            }
        before = self.db.select("analyses", {"reference_id": f"eq.{reference_id}", "select": "model_version"})
        self.db.insert("analyses", analysis_row, upsert_on="reference_id")
        upgraded = bool(before) and _fallback(before[0]) and not _fallback(analysis_row)

        clip = get_clip(self.settings)
        text = _embed_text(analysis_row)
        row = {
            "reference_id": reference_id,
            "user_id": user_id,
            "model_version": clip.version,
            "image_embedding": _vec(clip.image(image)) if image is not None else None,
            "text_embedding": _vec(clip.text(text)) if text else None,  # NoClip: both None
        }
        if (structure := get_structure(self.settings)) is not None:  # columns from migration 0011
            row["structure_embedding"] = _vec(structure.image(image)) if image is not None else None
            row["structure_version"] = structure.version
        self.db.insert("embeddings", row, upsert_on="reference_id")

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

    # ---------- design (one image's DESIGN.md) ----------

    def design(self, user_id: str, reference_id: str, params: dict, progress=None) -> None:
        """Screenshot + Measured JSON → DESIGN.md (worker/design.py), saved in `image_designs`.
        Waits for the image's analysis, whose measurements it reuses (no second OCR)."""
        if self.queue.has_open("analyze", [reference_id]):
            raise Defer("the image is still being analysed", seconds=15)
        loaded = design_input(self.settings, self.db, user_id, reference_id)
        if loaded is None:
            return
        image, measured, context = loaded
        fresh = _fresh(params, reference_id)
        route = generation.selected_route(self.settings, params)
        with fresh:
            markdown, model, kind, fallback_from = design.write(self.settings, image, measured, context=context,
                                                                progress=progress, route=route)
        self.db.insert("image_designs", {"reference_id": reference_id, "user_id": user_id, "markdown": markdown,
                                         "model": model, "kind": kind, "fallback_from": fallback_from,
                                         "updated_at": _now()}, upsert_on="reference_id")
        log.info("DESIGN.md for %s written (%s, %s%s)", reference_id, kind, model,
                 f", fallback from {fallback_from}" if fallback_from else "")

    # ---------- cluster ----------

    def cluster(self, user_id: str, board_id: str) -> None:
        plan = self.plan_clusters(user_id, board_id)
        if plan is None:
            return
        # Replace only previous *suggestions*; accepted, user-made and rejected clusters stay.
        if plan.stale:
            self.db.delete("clusters", {"id": in_list(plan.stale)})

        for s, name, summary in plan.named:
            created = self.db.insert("clusters", {
                "board_id": board_id, "user_id": user_id, "name": name, "ai_name": name,
                "summary": summary, "status": "suggested", "source": "ai",
            })[0]
            self.db.insert("cluster_members", [
                {"cluster_id": created["id"], "reference_id": r, "user_id": user_id, "score": round(score, 4)}
                for r, score in s.members.items()
            ])
        self.db.update("boards", {"id": f"eq.{board_id}"}, {"clustered_at": _now()})
        log.info("board %s: %d references → %d suggestions (%d by style), weights %s", board_id, len(plan.ids),
                 len(plan.named), plan.by_style, plan.weights)

    def plan_clusters(self, user_id: str, board_id: str, *, method: str | None = None, design_features_on: bool = True,
                      learn: bool | None = None, refine_on: bool | None = None, name: bool = True,
                      style_pass: bool | None = None) -> ClusterPlan | None:
        """The clusters a run would suggest, without writing them (cluster_eval runs variants).
        Defaults follow the settings; `method="legacy"` with `design_features_on=False` is the
        earlier algorithm (the eval's baseline)."""
        method = method or self.settings.cluster_method
        learn = self.settings.cluster_learn if learn is None else learn
        refine_on = self.settings.cluster_refine if refine_on is None else refine_on
        style_pass = self.settings.cluster_style_pass if style_pass is None else style_pass
        items = self.db.select("board_items", {"board_id": f"eq.{board_id}", "user_id": f"eq.{user_id}", "select": "reference_id"})
        ids_on_board = [i["reference_id"] for i in items]
        if not ids_on_board:
            return None
        self._wait_for_analyses(board_id, ids_on_board)
        structure = get_structure(self.settings)
        columns = "reference_id,model_version,image_embedding,text_embedding" + (
            ",structure_embedding,structure_version" if structure is not None else "")
        emb = {e["reference_id"]: e for e in self.db.select("embeddings", {
            "reference_id": in_list(ids_on_board), "user_id": f"eq.{user_id}", "select": columns})}
        ana = {a["reference_id"]: a for a in self.db.select("analyses", {
            "reference_id": in_list(ids_on_board), "user_id": f"eq.{user_id}",
            "select": "reference_id,tags,mood,components,effects,caption,palette,observed,model_version,inferred,"
                      "picked:raw->design_styles"})}
        self._refresh(user_id, [r for r in ids_on_board if r in emb], emb, ana, structure, design_features_on)

        ids, images, texts, structures, feats = self._inputs(ids_on_board, emb, ana, structure, design_features_on)
        tags = {r: [] if _fallback(ana.get(r)) else (ana[r].get("tags") or []) + (ana[r].get("mood") or []) for r in ids}
        sim_tags = [tags[r] + ([] if _fallback(ana.get(r)) else ana[r].get("components") or []) for r in ids]

        existing = self.db.select("clusters", {"board_id": f"eq.{board_id}", "select": "id,name,status,source,cluster_members(reference_id)"})
        members_of = lambda c: {m["reference_id"] for m in c["cluster_members"]}  # noqa: E731
        rejected = [members_of(c) for c in existing if c["status"] == "rejected"]
        protected = [members_of(c) for c in existing if c["status"] == "accepted" or c["source"] == "user"]
        stale = [c["id"] for c in existing if c["status"] == "suggested" and c["source"] == "ai"]
        keep_names = {c["name"].lower() for c in existing if c["id"] not in stale}

        # 1. By named design style (ASCII Art, Neo-Brutalism, …): each reference's styles are scored
        #    and saved with its analysis; a style shared by 2+ references is a cluster.
        calls = self._style_calls(ids, images, texts, ana)
        if name:  # a dry run (cluster_eval) leaves the stored styles alone
            self._save_styles(ids, calls, ana)
        groups = [g for g in style_groups(ids, calls) if BY_KEY[g.style].name.lower() not in keep_names] if style_pass else []
        kept = {id(s) for s in filter_known([g.suggestion for g in groups], rejected, protected)}
        named = [(g.suggestion, BY_KEY[g.style].name, _style_summary(g.style)) for g in groups if id(g.suggestion) in kept]

        # 2. What no style covers: grouped by look (picture, captions, tags, palette, type, layout).
        weights = dict(SIM_WEIGHTS if design_features_on else LEGACY_WEIGHTS)
        covered = {r for g in groups for r in g.suggestion.members}
        rest = [i for i, r in enumerate(ids) if r not in covered]
        leftover = []
        if len(rest) >= 4:
            parts = part_similarities(images, texts, sim_tags, feats if design_features_on else None,
                                      structures if structure is not None else None)
            if learn:
                # The user's own decisions (accepted, own and rejected clusters) fit the blend: this
                # board's first, then the user's other boards' when this one has too few (§12.4).
                rows = pair_rows(parts, pair_labels(ids, protected, rejected))
                learned = fit_weights(rows) or fit_weights(
                    rows + self._user_pair_rows(user_id, board_id, structure, design_features_on))
                if learned:
                    weights = learned
            sim = blend(parts, weights)[np.ix_(rest, rest)]
            leftover = filter_known(suggest_from_similarity([ids[i] for i in rest], sim, tags, method=method,
                                                            selection=self.settings.cluster_selection),
                                    rejected, protected)
        names = name_clusters(self.settings, [
            {"tags": [tags.get(r, []) for r in s.members], "captions": [ana.get(r, {}).get("caption") for r in s.members]}
            for s in leftover
        ], [c["name"] for c in existing if c["id"] not in stale] + [n for _, n, _ in named]) if name else [
            ("Cluster", None) for _ in leftover]
        n_style = len(named)
        named += [(s, nm, summary) for s, (nm, summary) in zip(leftover, names)]

        # 3. The model reviews the result: outliers out, near-duplicate clusters merged (§12.5).
        edits: list[str] = []
        if refine_on and named:
            style_names = {r: [BY_KEY[k].name for k, _ in picks] for r, picks in zip(ids, calls)}
            order = [list(s.members) for s, _, _ in named]
            review = refine.refine(self.settings, [
                {"name": nm, "members": [{"caption": ana.get(r, {}).get("caption"), "styles": style_names.get(r, [])}
                                         for r in members[:refine.MAX_CAPTIONS]]}
                for (_, nm, _), members in zip(named, order)])
            edit = refine.apply([s for s, _, _ in named], [m[:refine.MAX_CAPTIONS] for m in order], review)
            edits = edit.reasons
            n_style -= sum(1 for i in edit.merged if i < n_style)
            named = [t for t in named if t[0].members]
        return ClusterPlan(ids=ids, named=named, stale=stale, by_style=n_style, weights=weights, edits=edits)

    def _inputs(self, refs: list[str], emb: dict, ana: dict, structure, design_on: bool):
        """Per reference with something to compare on: (ids, image vectors, caption vectors,
        structure vectors, design features), each list in the same order."""
        clip_version = get_clip(self.settings).version
        ids, images, texts, structures, feats = [], [], [], [], []
        for r in refs:
            e = emb.get(r)
            if e is None:
                continue
            current = e.get("model_version") == clip_version  # another model's vectors can't be compared
            img = _parse_vec(e.get("image_embedding")) if current else None
            txt = _parse_vec(e.get("text_embedding")) if current else None
            a = ana.get(r) or {}
            obs = a.get("observed") or {}
            f = design_features(obs.get("measured"), a.get("palette"), obs.get("layout_metrics")) if design_on else None
            has_design = f is not None and (bool(f.palette) or f.layout is not None)
            if img is None and txt is None and _fallback(a) and not has_design:
                continue  # nothing to compare on (no CLIP, only fallback tags, nothing measured)
            ids.append(r)
            images.append(img)
            # Fallback analyses (no model) carry generic tags: those would group references by the
            # gap in their data, so they are compared on the picture (and what code measured) alone.
            texts.append(None if _fallback(a) else txt)
            ok = structure is not None and e.get("structure_version") == structure.version
            structures.append(_parse_vec(e.get("structure_embedding")) if ok else None)
            feats.append(f)
        return ids, images, texts, structures, feats

    def _user_pair_rows(self, user_id: str, board_id: str, structure, design_on: bool) -> list:
        """Labelled pairs (cluster.pair_rows) from the user's decisions on their other boards, so the
        blend is fitted per user once they have enough, not per board. Each board's decided
        references are compared among themselves (stored values only, nothing re-embedded)."""
        decided = self.db.select("clusters", {
            "user_id": f"eq.{user_id}", "board_id": f"neq.{board_id}",
            "select": "board_id,status,source,cluster_members(reference_id)"})
        by_board: dict[str, list[dict]] = {}
        for c in decided:
            if c["status"] in ("accepted", "rejected") or c["source"] == "user":
                by_board.setdefault(c["board_id"], []).append(c)
        rows: list = []
        for b, clusters in list(by_board.items())[:LEARN_BOARDS]:
            pos = [{m["reference_id"] for m in c["cluster_members"]} for c in clusters
                   if c["status"] == "accepted" or c["source"] == "user"]
            neg = [{m["reference_id"] for m in c["cluster_members"]} for c in clusters if c["status"] == "rejected"]
            refs = list(dict.fromkeys(r for g in pos + neg for r in g))[:LEARN_REFS]
            if len(refs) < 3:
                continue
            columns = "reference_id,model_version,image_embedding,text_embedding" + (
                ",structure_embedding,structure_version" if structure is not None else "")
            emb = {e["reference_id"]: e for e in self.db.select("embeddings", {
                "reference_id": in_list(refs), "user_id": f"eq.{user_id}", "select": columns})}
            ana = {a["reference_id"]: a for a in self.db.select("analyses", {
                "reference_id": in_list(refs), "user_id": f"eq.{user_id}",
                "select": "reference_id,tags,mood,components,palette,observed,model_version"})}
            ids, images, texts, structures, feats = self._inputs(refs, emb, ana, structure, design_on)
            labels = pair_labels(ids, pos, neg)
            if len(ids) < 3 or not labels:
                continue
            sim_tags = [[] if _fallback(ana.get(r)) else (ana[r].get("tags") or []) + (ana[r].get("mood") or [])
                        + (ana[r].get("components") or []) for r in ids]
            parts = part_similarities(images, texts, sim_tags, feats if design_on else None,
                                      structures if structure is not None else None)
            rows += pair_rows(parts, labels)
        return rows

    def _refresh(self, user_id: str, ids: list[str], emb: dict, ana: dict, structure, layout_on: bool) -> None:
        """Brings stored values up to date before clustering, in place and in the database: vectors
        from another CLIP model (CLIP_MODEL changed) or none (CLIP was off) are embedded again, missing
        structure vectors added, and layout metrics measured for references analysed before they
        existed. At most REFRESH_MAX references per run."""
        clip = get_clip(self.settings)
        need = []
        for r in ids:
            e, a = emb[r], ana.get(r) or {}
            stale_clip = clip.version != "none" and e.get("model_version") != clip.version
            no_structure = structure is not None and e.get("structure_version") != structure.version
            no_layout = layout_on and bool(a) and not (a.get("observed") or {}).get("layout_metrics")
            if stale_clip or no_structure or no_layout:
                need.append((r, stale_clip, no_structure, no_layout))
        if not need:
            return
        refs = {x["id"]: x for x in self.db.select("references", {
            "id": in_list([r for r, *_ in need[:REFRESH_MAX]]), "user_id": f"eq.{user_id}",
            "select": "id,file_path,thumbnail_path"})}
        done = 0
        for r, stale_clip, no_structure, no_layout in need[:REFRESH_MAX]:
            ref = refs.get(r)
            path = ref and (owned_path(ref.get("thumbnail_path"), user_id) or owned_path(ref.get("file_path"), user_id))
            image = None
            if path:
                try:
                    image = _open(self.db.download(path))
                except Exception as err:  # noqa: BLE001 - this reference is compared on what it has
                    log.warning("image of %s not read for re-embedding: %s", r, str(err)[:200])
            a = ana.get(r) or {}
            values: dict = {}
            if stale_clip:
                text = _embed_text(a) if not _fallback(a) else ""
                values.update({"model_version": clip.version,
                               "image_embedding": _vec(clip.image(image)) if image is not None else None,
                               "text_embedding": _vec(clip.text(text)) if text else None})
            if no_structure and image is not None:
                values.update({"structure_embedding": _vec(structure.image(image)), "structure_version": structure.version})
            if values:
                self.db.update("embeddings", {"reference_id": f"eq.{r}"}, values)
                emb[r].update(values)
            if no_layout and image is not None:
                obs = dict(a.get("observed") or {})
                canvas = ((obs.get("measured") or {}).get("colors") or {}).get("canvas")
                if (layout := _layout(image, canvas)) is not None:
                    obs["layout_metrics"] = layout
                    self.db.update("analyses", {"reference_id": f"eq.{r}"}, {"observed": obs})
                    a["observed"] = obs
            done += 1
        log.info("refreshed %d references before clustering (%d waiting)", done, max(0, len(need) - REFRESH_MAX))

    def _style_calls(self, ids: list[str], images: list, texts: list, ana: dict) -> list[list[tuple[str, float]]]:
        """Each reference's confident design styles (styles.py), best first, as (key, score)."""
        global _style_matrix
        clip = get_clip(self.settings)
        if _style_matrix is None or _style_matrix[0] != clip.version:
            # NoClip: no vectors to score against the style prompts, so the words decide alone.
            _style_matrix = (clip.version, style_text_matrix(clip.text) if clip.version != "none"
                             else np.zeros((len(BY_KEY), 1)))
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


def _fresh(params: dict, salt: str):
    """Regenerate: skip stored model answers (cache.fresh), as design.md's Regenerate does."""
    import contextlib

    from . import cache

    return cache.fresh(f"design:{salt}:{params.get('nonce', '')}") if params.get("fresh") else contextlib.nullcontext()



def design_input(settings: Settings, db, user_id: str, reference_id: str):
    """(image, measured, context) for one reference's DESIGN.md, or None when it is gone. Reuses the
    analysis' measurements (no second OCR). Also used by `python -m worker compare-models`."""
    rows = db.select("references", {"id": f"eq.{reference_id}", "user_id": f"eq.{user_id}", "select": "*"})
    if not rows:
        return None
    ref = rows[0]
    meta = ref.get("metadata") or {}
    image = None
    path = owned_path(ref.get("file_path"), user_id) or owned_path(ref.get("thumbnail_path"), user_id)
    if path:
        image = _open(db.download(path))
    analysis = db.select("analyses", {"reference_id": f"eq.{reference_id}", "select": "observed", "limit": "1"})
    measured = measure.parse(((analysis[0].get("observed") or {}).get("measured")) if analysis else None)
    if measured is None:
        measured = measure.measure(image, meta.get("measured"), fonts=settings.measure_fonts)
    page = ref.get("page_url") or ref.get("source_url") or ""
    # The prompt names the site and its website (as in training); the raw DOM adds nav/button styles.
    context = {"title": ref.get("title"), "host": urlparse(page).hostname, "url": page, "dom": meta.get("measured")}
    return image, measured, context

def remeasure_fonts(db, user_id: str, log=log.info) -> dict:
    """Fonts for analyses stored without any (made by a build without OCR): reads them from each
    image (and its page's DOM values) and adds them to observed.measured. Colours and everything
    else in the analysis are kept. `python -m worker remeasure-fonts`."""
    if not measure.ocr_available():
        raise RuntimeError("OCR (rapidocr) isn't installed here, so fonts can't be read from pixels")
    counts = {"checked": 0, "updated": 0, "skipped": 0}
    for row in db.select("analyses", {"user_id": f"eq.{user_id}", "select": "reference_id,observed"}):
        counts["checked"] += 1
        observed = row.get("observed") or {}
        old = measure.parse(observed.get("measured"))
        if old is not None and old.fonts:
            counts["skipped"] += 1
            continue
        refs = db.select("references", {"id": f"eq.{row['reference_id']}", "user_id": f"eq.{user_id}", "select": "*"})
        if not refs:
            counts["skipped"] += 1
            continue
        ref = refs[0]
        path = owned_path(ref.get("file_path"), user_id) or owned_path(ref.get("thumbnail_path"), user_id)
        image = _open(db.download(path)) if path else None
        new = measure.measure(image, (ref.get("metadata") or {}).get("measured"), fonts=True)
        if new is None or not new.fonts:
            counts["skipped"] += 1
            continue
        merged = old.model_copy(update={"fonts": new.fonts, "type_scale": old.type_scale or new.type_scale}) if old else new
        db.update("analyses", {"reference_id": f"eq.{row['reference_id']}"},
                  {"observed": {**observed, "measured": merged.model_dump()}})
        counts["updated"] += 1
        log("fonts for %s: %s", row["reference_id"], ", ".join(sorted(new.fonts)))
    return counts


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


def _embed_text(analysis: dict) -> str:
    """What the caption embedding is made of: caption, tags and mood."""
    return " ".join(filter(None, [analysis.get("caption"), ", ".join(analysis.get("tags") or []),
                                  ", ".join(analysis.get("mood") or [])]))


def _layout(image: Image.Image | None, canvas: str | None) -> dict | None:
    """features.layout_metrics, or None when there's no picture or it can't be read."""
    if image is None:
        return None
    try:
        return layout_metrics(image, canvas)
    except Exception as err:  # noqa: BLE001 - layout is one optional clustering signal
        log.warning("layout metrics failed: %s", str(err)[:200])
        return None


def _vec(v: np.ndarray | None) -> str | None:
    return None if v is None else "[" + ",".join(f"{x:.6f}" for x in v.tolist()) + "]"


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
