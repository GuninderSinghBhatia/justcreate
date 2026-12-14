"""Entry points.

    uv run python -m worker serve   # FastAPI on :8100 + background job loop (the normal way)
    uv run python -m worker once    # run all due jobs, then exit (tests, cron)
    uv run python -m worker eval    # cluster-quality numbers for the weekly metric
    uv run python -m worker cluster-eval <labels.json> [--variants baseline,umap,...] [--refine] [--local]
    uv run python -m worker cluster-eval --template <board> [--local] > labels.json
                                       # clustering vs hand-grouped boards (worker/cluster_eval.py)
    uv run python -m worker reanalyze  # re-run AI analysis on fallback-tagged references
    uv run python -m worker queue      # jobs waiting / running / failed, and the failed ones
    uv run python -m worker retry <job id> ... | --all   # put failed (dead-letter) jobs back
    uv run python -m worker boards     # the local store's boards (desktop app)
    uv run python -m worker export <board> <folder | file.zip> [--zip]   # a board, images + board.json
    uv run python -m worker app        # the desktop app (local only, no Supabase)
    uv run python -m worker native-host   # what the browser starts (stdin/stdout); see native_host.py
    uv run python -m worker register --dev [--dry-run] | unregister --dev   # browsers → this checkout
    uv run python -m worker settings   # open the desktop app's page (settings, metrics, logs)
    uv run python -m worker keys list | set <NAME> | delete <NAME>   # API keys in the OS keychain
    uv run python -m worker logs [--level warning] [--job <id>] [--search text] [-n 100] [--file path]
    uv run python -m worker measure-image <file>   # colours + fonts measured from pixels, as JSON
    uv run python -m worker measure <file> [--dom measured.json] [--no-fonts] [--prompt]
                                       # measure(): the Measured JSON the model is given (or its prompt text)
    uv run python -m worker hf-check   # the fine-tuned model's endpoint: warm-up, DESIGN.md, SpecSections JSON
    uv run python -m worker compare-models [--images 20] [--clusters 20] [--out folder] [--fresh]
                                       # local images / clusters through the fine-tuned and the current model
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time

if sys.argv[1:2] == ["app"]:
    # The desktop app runs in the background next to everything else on the computer: one BLAS thread per
    # job (numpy / scikit-learn), set before numpy loads. Many threads per runner exhausted OpenBLAS's
    # buffers on a busy machine and killed the process.
    for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_var, "1")

from . import cache, logs, metrics
from .config import load_settings
from .db import Supabase
from .jobs import Worker
from .jobs import remeasure_fonts as remeasure
from .llm import warm_up
from .queue import JobQueue, open_queue

REQUEUE_SECONDS = 3600

logs.setup(json_console=os.environ.get("LOG_FORMAT", "").lower() == "json")  # redacted; JSON for containers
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

    @app.get("/metrics")
    def get_metrics() -> dict:
        """Latency p50/p95, TTFT, tokens/sec, errors, retries, tokens, cache hit rate (this process)."""
        return metrics.snapshot()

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
        log.warning("LLM_PROVIDER=hf but HF_BASE_URL / HF_API_KEY / HF_MODEL are not all set, or HF_BASE_URL is not "
                    "https: using %s", settings.provider or "no model")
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


def cluster_eval() -> None:
    """Hand-grouped boards vs the clustering variants (worker/cluster_eval.py). --local: the desktop
    app's store (JUSTCREATE_HOME) instead of Supabase."""
    import argparse
    import dataclasses
    import json
    from pathlib import Path

    from . import cluster_eval as ce

    parser = argparse.ArgumentParser(prog="python -m worker cluster-eval")
    parser.add_argument("labels", nargs="?")
    parser.add_argument("--template", metavar="BOARD")
    parser.add_argument("--variants", default=",".join(ce.DEFAULT_VARIANTS))
    parser.add_argument("--refine", action="store_true", help="also the LLM refinement variant (one call per board)")
    parser.add_argument("--local", action="store_true")
    args = parser.parse_args(sys.argv[2:])
    # Captions hold any character; a Windows console (cp1252) can't print them, so JSON goes out as UTF-8.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if not args.labels and not args.template:
        parser.error("give a labels file, or --template <board>")
    variants = [v.strip() for v in args.variants.split(",") if v.strip()] + (["refine"] if args.refine else [])
    if unknown := [v for v in variants if v not in ce.VARIANTS]:
        parser.error(f"unknown variants {unknown}; known: {', '.join(ce.VARIANTS)}")

    store = None
    if args.local:
        from .localdb import LOCAL_USER, LocalDB
        from .store import LocalStore

        settings = load_settings(require_supabase=False, desktop=True)
        settings = dataclasses.replace(settings, job_store="sqlite", job_db_path=os.environ.get("JOB_DB_PATH") or str(
            Path(settings.local_home) / "jobs.db"))
        store = LocalStore(settings.local_home)
        db = LocalDB(store)

        def resolve(board: str) -> tuple[str, str]:
            return store.find_board(board)["id"], LOCAL_USER
    else:
        settings = load_settings()
        db = Supabase(settings)

        def resolve(board: str) -> tuple[str, str]:
            rows = db.select("boards", {"id": f"eq.{board}", "select": "id,user_id"})
            if not rows:
                raise SystemExit(f"no board {board}")
            return rows[0]["id"], rows[0]["user_id"]
    try:
        if args.template:
            board_id, user_id = resolve(args.template)
            print(json.dumps(ce.template(db, user_id, board_id), indent=2, ensure_ascii=False))
            return
        boards, user = [], None
        for entry in ce.load(args.labels):
            board_id, user_id = resolve(entry["board"])
            if user not in (None, user_id):
                raise SystemExit("all boards in one labels file must belong to one user")
            user = user_id
            boards.append((board_id, entry["groups"]))
        result = ce.run(Worker(settings, db), user, boards, variants)
        print(json.dumps(result, indent=2))
        for name in variants:
            m = result[name]["mean"]
            log.info("%-12s ari %s  unclustered %s  chaining %s  clusters %s", name, m["ari"], m["unclustered"],
                     m["chaining"], m["clusters"])
    finally:
        (store or db).close()


def desktop_app() -> None:
    from .desktop import main

    raise SystemExit(main())


def native_host() -> None:
    from .native_host import main

    main()


def register() -> None:
    from .install import main

    raise SystemExit(main(sys.argv[1:]))


def open_settings() -> None:
    """Opens the running desktop app's page (settings, metrics, logs) in the app window."""
    from pathlib import Path

    from .desktop import already_running
    from .ui import open_in_browser

    info = already_running(Path(load_settings(require_supabase=False).local_home))
    if info is None:
        raise SystemExit("the desktop app isn't running (start it with: python -m worker app)")
    raise SystemExit(0 if open_in_browser(info) else 1)


def keys() -> None:
    """API keys in the OS keychain (what the installed app reads; development uses .env)."""
    import getpass

    from . import keychain

    args = sys.argv[2:]
    try:
        if args[:1] == ["list"] or not args:
            for name in keychain.SECRET_NAMES:
                print(f"{name:<20} {keychain.hint(keychain.get_secret(name)) or '-'}")
        elif args[:1] == ["set"] and len(args) == 2:
            keychain.set_secret(args[1], getpass.getpass(f"{args[1]} (input hidden): "))
            print(f"{args[1]} saved in the keychain")
        elif args[:1] == ["delete"] and len(args) == 2:
            keychain.delete_secret(args[1])
            print(f"{args[1]} removed")
        else:
            raise SystemExit("usage: python -m worker keys list | set <NAME> | delete <NAME>")
    except (ValueError, keychain.KeychainUnavailable) as err:
        raise SystemExit(str(err)) from err


def show_logs() -> None:
    """The desktop app's JSON log, filtered: --level, --job (request id), --search, -n, --file."""
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(prog="python -m worker logs")
    parser.add_argument("--level", default="info")
    parser.add_argument("--job", default=None)
    parser.add_argument("--search", default=None)
    parser.add_argument("-n", type=int, default=100)
    parser.add_argument("--file", default=None)
    parser.add_argument("--json", action="store_true", help="print the raw JSON lines")
    args = parser.parse_args(sys.argv[2:])
    path = Path(args.file) if args.file else Path(load_settings(require_supabase=False).local_home) / "logs" / "app.log"
    for entry in logs.read(path, level=args.level, request_id=args.job, search=args.search, limit=args.n):
        if args.json:
            print(json.dumps(entry, ensure_ascii=False))
            continue
        rid = f" [{entry['request_id']}]" if entry.get("request_id") else ""
        print(f"{entry.get('ts', '')} {str(entry.get('level', '')).upper()} {entry.get('logger', '')}{rid}: {entry.get('msg', '')}")
        if entry.get("exc"):
            print(entry["exc"])


def measure_image() -> None:
    """Measure tools, input B, on one image file: OCR once, text boxes feed the ink colour."""
    import json
    from PIL import Image

    from .fonts import measure_fonts_image, read_text
    from .palette import measure_colors_image

    if len(sys.argv) < 3:
        raise SystemExit("usage: python -m worker measure-image <file>")
    image = Image.open(sys.argv[2])
    started = time.monotonic()
    lines = read_text(image)
    out = {"colors": measure_colors_image(image, [l.box for l in lines]).model_dump(),
           "fonts": measure_fonts_image(image, lines).model_dump(),
           "seconds": round(time.monotonic() - started, 2)}
    print(json.dumps(out, indent=2, ensure_ascii=False))


def measure_reference() -> None:
    """measure() on one image, with the page's DOM values if given (DomMeasured JSON, e.g. a
    reference's metadata.measured): what the analysis model is given before it writes."""
    import argparse
    import json
    from PIL import Image

    from . import measure

    p = argparse.ArgumentParser(prog="python -m worker measure")
    p.add_argument("file", nargs="?", help="the image (optional with --dom)")
    p.add_argument("--dom", help="a JSON file with the extension's DomMeasured")
    p.add_argument("--no-fonts", action="store_true", help="skip OCR (fonts from pixels)")
    p.add_argument("--prompt", action="store_true", help="print the prompt text instead of the JSON")
    args = p.parse_args(sys.argv[2:])
    if not args.file and not args.dom:
        p.error("give an image, --dom, or both")
    image = Image.open(args.file) if args.file else None
    dom = json.loads(open(args.dom, encoding="utf-8").read()) if args.dom else None
    started = time.monotonic()
    m = measure.measure(image, dom, fonts=not args.no_fonts)
    if m is None:
        raise SystemExit("nothing could be measured")
    if args.prompt:
        print(measure.prompt_block(m))
    else:
        print(json.dumps({**m.model_dump(), "seconds": round(time.monotonic() - started, 2)}, indent=2, ensure_ascii=False))


def hf_check() -> None:
    """COLOR_FONT_TOOLS.md §19 smoke test, with the desktop app's settings (settings.json + keychain)."""
    from . import hf_rollout

    settings = load_settings(require_supabase=False, desktop=True)
    raise SystemExit(0 if hf_rollout.check(settings) else 1)


def compare_models() -> None:
    """§18.9: the same local images and clusters through both models; writes compare.html."""
    import argparse
    from pathlib import Path

    from . import hf_rollout
    from .localdb import LOCAL_USER, LocalDB
    from .store import LocalStore

    p = argparse.ArgumentParser(prog="python -m worker compare-models")
    p.add_argument("--images", type=int, default=20, help="images (one per board in turn)")
    p.add_argument("--clusters", type=int, default=20, help="clusters (kept first), 0 = none")
    p.add_argument("--out", default="model-compare", help="output folder")
    p.add_argument("--fresh", action="store_true", help="don't reuse cached model answers")
    args = p.parse_args(sys.argv[2:])
    settings = load_settings(require_supabase=False, desktop=True)
    store = LocalStore(settings.local_home)
    try:
        summary = hf_rollout.compare(settings, LocalDB(store), LOCAL_USER, images=args.images, clusters=args.clusters,
                                     out_dir=Path(args.out), fresh=args.fresh)
    finally:
        store.close()
    print(json.dumps(summary, indent=1))
    print(f"side by side: {Path(args.out).resolve() / 'compare.html'}")


def remeasure_fonts() -> None:
    """Fonts for the desktop library's images that were analysed without OCR (see jobs.remeasure_fonts)."""
    from .localdb import LOCAL_USER, LocalDB
    from .store import LocalStore

    settings = load_settings(require_supabase=False, desktop=True)
    store = LocalStore(settings.local_home)
    try:
        print(json.dumps(remeasure(LocalDB(store), LOCAL_USER, log=log.info)))
    finally:
        store.close()


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    local = {"app": desktop_app, "native-host": native_host, "register": register, "unregister": register,
             "settings": open_settings, "keys": keys, "logs": show_logs, "measure-image": measure_image,
             "measure": measure_reference, "hf-check": hf_check, "compare-models": compare_models,
             "remeasure-fonts": remeasure_fonts}
    if command == "cluster-eval":  # Supabase, or the local store with --local
        cluster_eval()
        raise SystemExit(0)
    if command in local:  # no Supabase settings needed
        local[command]()
        raise SystemExit(0)
    {"serve": serve, "once": once, "eval": evaluate, "reanalyze": reanalyze, "queue": queue_status,
     "retry": retry, "boards": boards, "export": export}.get(command, serve)()
