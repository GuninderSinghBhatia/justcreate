"""Entry points.

    uv run python -m worker serve   # FastAPI on :8100 + background job loop (the normal way)
    uv run python -m worker once    # run all due jobs, then exit (tests, cron)
    uv run python -m worker eval    # cluster-quality numbers for the weekly metric
    uv run python -m worker reanalyze  # re-run AI analysis on fallback-tagged references
    uv run python -m worker queue      # jobs waiting / running / failed, and the failed ones
    uv run python -m worker retry <job id> ... | --all   # put failed (dead-letter) jobs back
    uv run python -m worker boards     # the local store's boards (desktop app)
    uv run python -m worker export <board> <folder | file.zip> [--zip]   # a board, images + board.json
    uv run python -m worker app        # the desktop app (local only, no Supabase)
    uv run python -m worker native-host   # what the browser starts (stdin/stdout); see native_host.py
    uv run python -m worker register --dev [--dry-run] | unregister --dev   # browsers → this checkout
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time

from . import cache
from .config import load_settings
from .db import Supabase
from .jobs import Worker
from .llm import warm_up
from .queue import JobQueue, open_queue

REQUEUE_SECONDS = 3600

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("worker")


def serve() -> None:
    import uvicorn
    from fastapi import FastAPI

    settings = load_settings()
    wake = threading.Event()
    app = FastAPI(title="JustCreate worker")
    db = Supabase(settings)
    queue = open_queue(settings, db)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "provider": settings.provider, "analysis_model": settings.analysis_model_name,
                "text_provider": settings.provider_for("spec"), "llm_cache": cache.stats}

    @app.post("/wake")
    def wake_up() -> dict:
        wake.set()
        return {"ok": True}

    @app.get("/queue")
    def queue_status() -> dict:
        return {**queue.counts(), "accepting": queue.accepting(), "failed_jobs": queue.failed(20)}

    @app.post("/jobs/{job_id}/retry")
    def retry_job(job_id: str) -> dict:
        result = queue.retry(job_id)
        if result == "queued":
            wake.set()
        return {"ok": result in ("queued", "already-queued"), "result": result}

    if settings.local_store:
        from .store import LocalStore
        from .sync import SyncService, mount

        store = LocalStore(settings.local_home)
        # Backpressure from the job queue only when it is the local one (the desktop app's).
        mount(app, SyncService(store, settings, queue=queue if settings.job_store == "sqlite" else None))
        log.info("local store: %s (schema v%d); captures on POST /sync", store.home, store.version)

    def loop() -> None:
        worker = Worker(settings, db, queue)
        next_requeue = 0.0
        while True:
            try:
                # Fallback-tagged references get another try at a real analysis every hour.
                if time.monotonic() >= next_requeue:
                    next_requeue = time.monotonic() + REQUEUE_SECONDS
                    if queued := worker.requeue_fallbacks():
                        log.info("re-queued %d fallback-tagged references for analysis", queued)
                worker.run_due()
            except Exception:  # noqa: BLE001 - keep polling after transient failures
                log.exception("job loop error")
            wake.wait(settings.poll_seconds)
            wake.clear()

    if purged := cache.purge(settings):
        log.info("LLM cache: dropped %d expired answers", purged)
    threading.Thread(target=loop, daemon=True, name="jobs").start()
    if settings.provider_for("spec") == "hf":
        # A scaled-to-zero endpoint takes minutes to wake: start that now, not on the first design.md.
        threading.Thread(target=warm_up, args=(settings,), daemon=True, name="hf-warmup").start()
    log.info("LLM provider: %s (%s); names + design.md: %s", settings.provider or "none — metadata/colour tags",
             settings.analysis_model_name, settings.provider_for("spec") or "none")
    if settings.llm_provider == "hf" and not settings.hf_ready:
        log.warning("LLM_PROVIDER=hf but HF_BASE_URL / HF_API_KEY / HF_MODEL are not all set: using %s", settings.provider or "no model")
    # Local default: loopback only. Containers set HOST=0.0.0.0 and the platform's PORT.
    host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8100"))
    uvicorn.run(app, host=host, port=port, log_level="warning")


def once() -> None:
    settings = load_settings()
    db = Supabase(settings)
    try:
        ran = Worker(settings, db).run_due()
        log.info("ran %d jobs", ran)
    finally:
        db.close()


def reanalyze() -> None:
    """Re-queues references that only got fallback tags (no key yet, quota hit, outage)."""
    settings = load_settings()
    db = Supabase(settings)
    try:
        log.info("queued %d fallback-tagged references for re-analysis", Worker(settings, db).requeue_fallbacks())
    finally:
        db.close()


def _cli_queue(settings) -> tuple[Supabase, JobQueue]:
    db = Supabase(settings)
    return db, open_queue(settings, db)


def queue_status() -> None:
    settings = load_settings()
    db, queue = _cli_queue(settings)
    try:
        counts = queue.counts()
        print(f"pending {counts['pending']}, running {counts['running']}, failed {counts['failed']}"
              f"{'' if queue.accepting() else ' (full: only user-clicked jobs are taken)'}")
        for job in queue.failed():
            print(f"  {job['id']}  {job['kind']:<8} attempts {job['attempts']}  {(job.get('error') or '')[:100]}")
    finally:
        db.close()


def retry() -> None:
    """Puts dead-letter (failed) jobs back in the queue with fresh attempts."""
    settings = load_settings()
    db, queue = _cli_queue(settings)
    args = sys.argv[2:]
    try:
        ids = [j["id"] for j in queue.failed(limit=10_000)] if args == ["--all"] else args
        if not ids:
            raise SystemExit("usage: python -m worker retry <job id> ... | --all")
        for job_id in ids:
            log.info("%s: %s", job_id, queue.retry(job_id))
    finally:
        db.close()


def boards() -> None:
    """The local store's boards (desktop app): id, image count, name."""
    from .store import LocalStore

    store = LocalStore(load_settings().local_home)
    try:
        for board in store.boards():
            print(f"{board['id']}  {board['image_count']:>5} images  {board['name']}")
    finally:
        store.close()


def export() -> None:
    """python -m worker export <board id or name> <folder | file.zip> [--zip]"""
    from .store import LocalStore, NotFound

    args = [a for a in sys.argv[2:] if a != "--zip"]
    if len(args) != 2:
        raise SystemExit("usage: python -m worker export <board id or name> <folder | file.zip> [--zip]")
    store = LocalStore(load_settings().local_home)
    try:
        board = store.find_board(args[0])
        path = store.export_board(board["id"], args[1], as_zip=True if "--zip" in sys.argv else None)
        log.info("exported %s to %s", board["name"], path)
    except (NotFound, FileExistsError) as err:
        raise SystemExit(f"export failed: {err}") from err
    finally:
        store.close()


def evaluate() -> None:
    from .evaluate import report

    settings = load_settings()
    db = Supabase(settings)
    try:
        report(db)
    finally:
        db.close()


def desktop_app() -> None:
    from .desktop import main

    raise SystemExit(main())


def native_host() -> None:
    from .native_host import main

    main()


def register() -> None:
    from .install import main

    raise SystemExit(main(sys.argv[1:]))


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command in ("app", "native-host", "register", "unregister"):  # no Supabase settings needed
        {"app": desktop_app, "native-host": native_host, "register": register, "unregister": register}[command]()
        raise SystemExit(0)
    {"serve": serve, "once": once, "eval": evaluate, "reanalyze": reanalyze, "queue": queue_status,
     "retry": retry, "boards": boards, "export": export}.get(command, serve)()
