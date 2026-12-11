"""The desktop app's background process: what the installer starts at login.

    JustCreate.exe                    # installed app
    uv run python -m worker app       # the same from a checkout

Local only, no Supabase: the local store (Phase 5) on JUSTCREATE_HOME, captures from the native
messaging host on POST /sync, new images on GET /events, the SQLite job queue for backpressure, and
the auto-updater. It listens on 127.0.0.1 on a free port (DESKTOP_PORT to pin one) and writes
<JUSTCREATE_HOME>/app.json = {port, token, pid, version} for the host; the token is new every run and
/sync refuses requests without it. A second copy finds the first one answering and exits.

Not here yet: the AI job handlers still read Supabase, so local images aren't analysed yet; the
board UI is a later phase.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import logging.handlers
import os
import secrets
import socket
import sys
import threading
from pathlib import Path

import httpx

from .native_host import APP_FILE, read_app_info
from .version import APP_NAME, APP_VERSION

log = logging.getLogger("worker.desktop")


def create_app(settings, token: str, home: Path):
    from fastapi import FastAPI

    from .queue import open_queue
    from .store import LocalStore
    from .sync import SyncService, mount

    app = FastAPI(title=f"{APP_NAME} desktop app", docs_url=None, redoc_url=None, openapi_url=None)
    store = LocalStore(str(home))
    queue = open_queue(settings)

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "app": APP_NAME, "version": APP_VERSION, "pid": os.getpid()}

    mount(app, SyncService(store, settings, queue=queue), token=token)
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
    """A windowed app has no console: log to <home>/logs/app.log (never image data or keys)."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115 - for the process' life
    (home / "logs").mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(home / "logs" / "app.log", maxBytes=2_000_000, backupCount=3,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if sys.stderr is not None and not getattr(sys, "frozen", False):
        root.addHandler(logging.StreamHandler(sys.stderr))


def _register() -> None:
    """The installed app re-registers on every start (idempotent): covers a macOS install made with
    nobody logged in, and a browser profile or registry entry that was reset since."""
    from . import install

    try:
        install.apply(install.build_plan(dev=False),
                      install.WinRegistry() if install.current_platform() == "windows" else None)
    except Exception as err:  # noqa: BLE001 - captures still work if Chrome already knows the host
        log.warning("couldn't register with the browsers: %s", err)


def main() -> int:
    import uvicorn

    from . import updater
    from .config import _env, load_settings

    settings = load_settings(require_supabase=False)
    home = Path(settings.local_home)
    settings = dataclasses.replace(settings, local_store=True, job_store="sqlite")
    _logging(home)
    if running := already_running(home):
        log.info("already running (pid %s, port %s)", running.get("pid"), running.get("port"))
        return 0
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
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, log_level="warning", access_log=False))
    try:
        server.run(sockets=[sock])
    finally:
        stop.set()
        clear_app_info(home, token)
        app.state.store.close()
    return 0
