"""The desktop app's background process: what the installer starts at login.

    JustCreate.exe                    # installed app
    uv run python -m worker app       # the same from a checkout

Local only, no Supabase: the local store (Phase 5) on JUSTCREATE_HOME, captures from the native
messaging host on POST /sync, new images on GET /events, the SQLite job queue for backpressure, and
the auto-updater. It listens on 127.0.0.1 on a free port (DESKTOP_PORT to pin one) and writes
<JUSTCREATE_HOME>/app.json = {port, token, pid, version} for the host; the token is new every run and
/sync refuses requests without it. A second copy finds the first one answering, opens its page in
the app's own window (pywebview; the browser if there is none: worker/ui.py) and exits when it is
closed; that is what the Start menu entry does. Started from there with nothing running, the app
starts and then opens that window the same way.

Settings come from settings.json + the OS keychain (config.load_settings(desktop=True)). Logs are
JSON lines in <JUSTCREATE_HOME>/logs/app.log (redacted: worker/logs.py); uncaught exceptions go to
<JUSTCREATE_HOME>/crashes (worker/crash.py), sent only if the user turned crash reports on.

The AI pipeline runs here too (Pipeline): the same job handlers as the online worker (worker/jobs.py)
on the local store through worker/localdb.py, from the SQLite queue. Every saved image is analysed
(measure → model → tags), boards are clustered once 6 images are analysed, and design.md (per board or
cluster) and one image's DESIGN.md (the fine-tuned per-image model, worker/design.py) are written on
request from the board page (/ui/, worker/ui.py). CLIP isn't in the installer: clustering compares tags
and captions there (worker/embed.py NoClip).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

import httpx

from .native_host import APP_FILE, read_app_info
from .version import APP_NAME, APP_VERSION

log = logging.getLogger("worker.desktop")


SWEEP_SECONDS = 600  # images saved while no job could be queued, and fallback-tagged ones, are picked up this often
REWARM_SECONDS = 300  # a capture batch wakes a sleeping endpoint at most this often (Part 4 §25)


class Pipeline:
    """Runs queued jobs in a background thread: woken at once by wake(), else every `poll` seconds."""

    def __init__(self, settings, store, queue, poll: float = 2.0, events=None):
        from .jobs import Worker
        from .localdb import LocalDB

        self.db = LocalDB(store)
        self.store = store
        self.worker = Worker(settings, self.db, queue, on_event=events.publish if events else None)
        self.poll = poll
        self._warmed = float("-inf")
        self._warm_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def queue(self):
        return self.worker.queue

    def use(self, settings) -> None:
        """New settings (the settings page saved something): the next job runs with them."""
        self.worker.settings = settings

    def wake(self) -> None:
        self._wake.set()

    def captured(self) -> None:
        """A capture was queued for analysis: run it now, and wake a sleeping fine-tuned endpoint so
        the batch's design.md calls don't each wait out a cold start."""
        self.wake()
        self.warm()

    def warm(self, clock=time.monotonic) -> bool:
        """Starts a warm-up ping in the background unless the endpoint is up, off or limited, or one
        ran in the last REWARM_SECONDS. True when one was started."""
        from . import llm

        settings = self.worker.settings
        if not settings.hf_ready or llm.endpoint_status(settings)["state"] in ("up", "off", "limited"):
            return False
        with self._warm_lock:
            if clock() - self._warmed < REWARM_SECONDS:
                return False
            self._warmed = clock()
        threading.Thread(target=lambda: llm.warm_up(settings), name="hf-warm-up", daemon=True).start()
        return True

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="pipeline", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def sweep(self) -> int:
        """Queues analysis for images that have none and no open job (saved while the queue was
        full, or before this version), plus a new try for fallback-tagged ones."""
        from .localdb import LOCAL_USER
        from .queue import PRIORITY_BACKGROUND, QueueFull

        done = {r["ref_id"] for r in self.store.query("select ref_id from records where tbl = 'analyses'")}
        queued = 0
        for image in self.store.query("select id from images order by created_at"):
            if image["id"] in done or self.queue.has_open("analyze", [image["id"]]):
                continue
            try:
                if self.queue.enqueue(LOCAL_USER, "analyze", reference_id=image["id"], priority=PRIORITY_BACKGROUND) == "queued":
                    queued += 1
            except QueueFull:
                break
        try:
            queued += self.worker.requeue_fallbacks()
        except Exception:  # noqa: BLE001 - a sweep that fails is tried again next time
            log.exception("re-queueing fallback analyses failed")
        return queued

    def _loop(self) -> None:
        from . import llm

        self._warmed = time.monotonic()
        threading.Thread(target=lambda: llm.warm_up(self.worker.settings), name="hf-warm-up", daemon=True).start()
        last_sweep = float("-inf")
        while not self._stop.is_set():
            if time.monotonic() - last_sweep > SWEEP_SECONDS:
                last_sweep = time.monotonic()
                if n := self.sweep():
                    log.info("sweep queued %d analyses", n)
            try:
                self.worker.run_due()
            except Exception:  # noqa: BLE001 - the loop must survive anything a job does
                log.exception("running jobs failed")
            self._wake.wait(self.poll)
            self._wake.clear()


def create_app(settings, token: str, home: Path, *, pipeline: bool = True):
    from fastapi import FastAPI

    from . import crash, metrics, network, tools_api, ui
    from .config import load_settings
    from .queue import open_queue
    from .store import LocalStore
    from .sync import Events, SyncService, mount

    app = FastAPI(title=f"{APP_NAME} desktop app", docs_url=None, redoc_url=None, openapi_url=None)
    store = LocalStore(str(home))
    queue = open_queue(settings)
    app.state.settings = settings
    events = Events()  # captures and finished jobs → the board page's live view (/ui/api/events)
    app.state.events = events
    app.state.pipeline = Pipeline(settings, store, queue, events=events) if pipeline else None

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "app": APP_NAME, "version": APP_VERSION, "pid": os.getpid()}

    def reload() -> None:
        """After the settings page saved something: read settings.json + the keychain again."""
        fresh = load_settings(require_supabase=False, desktop=True)
        app.state.settings = dataclasses.replace(fresh, local_home=str(home), local_store=True, job_store="sqlite",
                                                 job_db_path=settings.job_db_path)
        crash.configure(fresh.crash_report_url, fresh.crash_reports)
        network.forget()  # another provider may live somewhere else
        if app.state.pipeline:
            app.state.pipeline.use(app.state.settings)

    # Every model call's token counts land in the daily `usage` table.
    metrics.add_sink(lambda r: store.record_usage(r.provider, r.model, r.task, r.input_tokens, r.output_tokens))
    wake = app.state.pipeline.wake if app.state.pipeline else None
    captured = app.state.pipeline.captured if app.state.pipeline else None
    app.state.sync = SyncService(store, settings, queue=queue, events=events, analyze=pipeline, on_queued=captured)
    mount(app, app.state.sync, token=token)  # the board page's uploads go through it too (worker/ui_canvas.py)
    sessions = ui.mount(app, home=home, token=token, store=store, reload=reload, queue=queue, wake=wake, events=events)
    tools_api.mount(app, token=token, sessions=sessions)  # Color and Font tools: /tools/*, /ui/api/tools/*
    app.state.store = store
    return app


def already_running(home: Path) -> dict | None:
    """The app.json of a copy that is running and answering, else None."""
    info = read_app_info(home)
    if info is None:
        return None
    try:
        response = httpx.get(f"http://127.0.0.1:{info['port']}/health", timeout=2.0, trust_env=False)
        if response.status_code == 200 and response.json().get("app") == APP_NAME:
            return info
    except (httpx.HTTPError, ValueError):
        pass
    return None


def write_app_info(home: Path, info: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / (APP_FILE + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # the token is for this user only
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(info, out)
    os.replace(tmp, home / APP_FILE)


def clear_app_info(home: Path, token: str) -> None:
    """Removes app.json if it is still ours (a newer copy may have replaced it)."""
    info = read_app_info(home)
    if info and info.get("token") == token:
        (home / APP_FILE).unlink(missing_ok=True)


def bind(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform != "win32":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(64)
    return sock


def _logging(home: Path) -> None:
    """A windowed app has no console: JSON lines in <home>/logs/app.log (redacted: never image data
    or keys), plus a text console when run from a checkout."""
    from . import logs

    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115 - for the process' life
    logs.setup(file=home / "logs" / "app.log", console=not getattr(sys, "frozen", False))


def _register() -> None:
    """The installed app re-registers on every start (idempotent): covers a macOS install made with
    nobody logged in, and a browser profile or registry entry that was reset since."""
    from . import install

    try:
        install.apply(install.build_plan(dev=False),
                      install.WinRegistry() if install.current_platform() == "windows" else None)
    except Exception as err:  # noqa: BLE001 - captures still work if Chrome already knows the host
        log.warning("couldn't register with the browsers: %s", err)


def _open_window_when_up(server, stop: threading.Event) -> None:
    """Started from the Start menu with nothing running: once the server answers, launch a second copy,
    which finds this one and opens the app window. The window lives in that process (it needs its
    main thread), so closing it leaves the background app running, as at login."""
    import subprocess

    while not server.started:
        if stop.wait(0.2):
            return
    command = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "worker", "app"]
    try:
        subprocess.Popen(command, close_fds=True)
    except OSError as err:
        log.warning("couldn't open the app window: %s", err)


def main(argv: list[str] | None = None) -> int:
    """argv: --background (start at login: never open the window)."""
    import uvicorn

    from . import crash, ui, updater
    from .config import _env, load_settings

    argv = sys.argv[2:] if argv is None and sys.argv[1:2] == ["app"] else (argv if argv is not None else sys.argv[1:])
    settings = load_settings(require_supabase=False, desktop=True)
    home = Path(settings.local_home)
    env = _env()
    settings = dataclasses.replace(
        settings, local_store=True, job_store="sqlite",
        # Everything in the app's own home unless set on purpose.
        job_db_path=env.get("JOB_DB_PATH") or str(home / "jobs.db"),
        llm_cache_path=env.get("LLM_CACHE_PATH") or str(home / "llm_cache.db"))
    _logging(home)
    if running := already_running(home):
        log.info("already running (pid %s, port %s)", running.get("pid"), running.get("port"))
        if "--background" not in argv:
            ui.open_in_browser(running)
        return 0
    crash.install(home, settings.crash_report_url, settings.crash_reports)
    if getattr(sys, "frozen", False):
        _register()
    token = secrets.token_urlsafe(32)
    app = create_app(settings, token, home)
    sock = bind(int(os.environ.get("DESKTOP_PORT", "0")))
    port = sock.getsockname()[1]
    write_app_info(home, {"port": port, "token": token, "pid": os.getpid(), "version": APP_VERSION})
    stop = threading.Event()
    updater.start(updater.UpdateConfig.from_env(_env()), stop)
    log.info("%s %s on 127.0.0.1:%d, library %s", APP_NAME, APP_VERSION, port, home)
    from . import cache

    cache.purge(settings)
    app.state.pipeline.start()
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, log_level="warning", access_log=False))
    if "--background" not in argv:
        threading.Thread(target=_open_window_when_up, args=(server, stop), daemon=True).start()
    try:
        server.run(sockets=[sock])
    finally:
        stop.set()
        app.state.pipeline.stop()
        clear_app_info(home, token)
        app.state.store.close()
    return 0
