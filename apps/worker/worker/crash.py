"""Crash reports: an uncaught exception (main thread or any other) is written to
<JUSTCREATE_HOME>/crashes/<time>-<id>.json, and a hard crash (segfault) to crashes/fatal.log.
Nothing leaves the machine unless the user turned crash reports on (settings screen) and
CRASH_REPORT_URL (https) is set; then pending reports are POSTed there on start, after a crash and
when the user turns them on, and removed once accepted.

A report holds the app version, OS, the exception type, its message (redacted, cut short) and the
stack as file:line function: no local variables, no prompts, images, keys or file contents.
"""

from __future__ import annotations

import faulthandler
import json
import logging
import platform
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

import httpx

from .logs import redact
from .version import APP_VERSION

log = logging.getLogger(__name__)
KEEP = 20  # newest reports kept on disk
_state: dict = {"folder": None, "url": None, "enabled": False}
_fatal_file = None  # open for the process' life: faulthandler writes to it on a hard crash


def report(exc_type, exc, tb, thread: str | None = None) -> dict:
    frames = [{"file": Path(f.filename).name, "line": f.lineno, "function": f.name}
              for f in traceback.extract_tb(tb)][-30:]
    return {
        "id": uuid.uuid4().hex,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "app_version": APP_VERSION,
        "os": f"{platform.system()} {platform.release()}",
        "python": platform.python_version(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "thread": thread,
        "type": getattr(exc_type, "__name__", str(exc_type)),
        "message": redact(" ".join(str(exc).split()))[:300],
        "stack": frames,
    }


def save(folder: Path, entry: dict) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{entry['time'].replace(':', '')}-{entry['id'][:8]}.json"
    path.write_text(json.dumps(entry, indent=1), "utf-8")
    for old in sorted(folder.glob("*.json"))[:-KEEP]:
        old.unlink(missing_ok=True)
    return path


def pending(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.json")) if folder.exists() else []


def upload(folder: Path, url: str | None, enabled: bool, client: httpx.Client | None = None) -> int:
    """Sends pending reports when the user opted in; returns how many were accepted."""
    if not enabled or not url:
        return 0
    if not url.lower().startswith("https://"):
        log.warning("CRASH_REPORT_URL must be https: not sending crash reports")
        return 0
    sent = 0
    own = client is None
    client = client or httpx.Client(timeout=10.0)
    try:
        for path in pending(folder):
            try:
                body = json.loads(path.read_text("utf-8"))
                response = client.post(url, json=body)
            except (OSError, ValueError, httpx.HTTPError) as err:
                log.info("crash report not sent: %s", type(err).__name__)
                break
            if response.status_code < 300:
                path.unlink(missing_ok=True)
                sent += 1
            elif response.status_code < 500:
                path.unlink(missing_ok=True)  # refused for good: don't resend forever
            else:
                break
    finally:
        if own:
            client.close()
    return sent


def _upload_later() -> None:
    folder, url, enabled = _state["folder"], _state["url"], _state["enabled"]
    if folder is not None and enabled and url:
        threading.Thread(target=upload, args=(folder, url, enabled), daemon=True, name="crash-upload").start()


def configure(url: str | None, enabled: bool) -> None:
    """The user's choice (settings screen) and where reports go; sends what is waiting if now on."""
    _state.update(url=url, enabled=bool(enabled))
    _upload_later()


def install(home: Path, url: str | None = None, enabled: bool = False) -> None:
    """Hooks sys.excepthook and threading.excepthook and enables faulthandler."""
    global _fatal_file
    folder = home / "crashes"
    folder.mkdir(parents=True, exist_ok=True)
    _state["folder"] = folder

    def on_crash(exc_type, exc, tb, thread=None) -> None:
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            return
        try:
            path = save(folder, report(exc_type, exc, tb, thread))
            log.critical("crashed: %s (report %s)", exc_type.__name__, path.name)
            _upload_later()
        except Exception:  # noqa: BLE001 - never fail inside the crash handler
            pass

    previous_hook = sys.excepthook

    def excepthook(exc_type, exc, tb):
        on_crash(exc_type, exc, tb, "main")
        previous_hook(exc_type, exc, tb)

    def thread_hook(args):
        if args.exc_type is not None and not issubclass(args.exc_type, SystemExit):
            on_crash(args.exc_type, args.exc_value, args.exc_traceback, getattr(args.thread, "name", None))

    sys.excepthook = excepthook
    threading.excepthook = thread_hook
    try:
        _fatal_file = open(folder / "fatal.log", "a", encoding="utf-8")  # noqa: SIM115
        faulthandler.enable(_fatal_file)
    except (OSError, RuntimeError, ValueError):
        pass
    configure(url, enabled)
