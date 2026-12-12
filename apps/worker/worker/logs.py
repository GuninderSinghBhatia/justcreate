"""Logging for the worker and the desktop app: structured JSON lines with a request id per job,
and a redaction filter on every handler so API keys, tokens and image data never reach a log.

    logs.setup(file=home / "logs" / "app.log")      # desktop app: JSON file (+ text console in dev)
    logs.setup(json_console=True)                    # containers: JSON on stderr (LOG_FORMAT=json)
    with logs.request("job-id"): ...                 # every line inside carries request_id
    logs.read(path, level="warning", request_id=...) # the log viewer

What is logged is decided where the log call is; this module is the safety net: known secret
values (the configured keys), key-shaped strings (sk-ant-…, gsk_…, hf_…, jcg_…, AIza…, Bearer …),
data: URLs and long base64 runs are replaced before a record is written.
"""

from __future__ import annotations

import contextvars
import json
import logging
import logging.handlers
import re
import sys
import threading
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

_request: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
_known: set[str] = set()
_known_lock = threading.Lock()

PATTERNS = [
    (re.compile(r"data:[\w/+.-]+;base64,[A-Za-z0-9+/=]+"), "[data url]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer [redacted]"),
    (re.compile(r"\b(?:sk-ant-|sk-|gsk_|hf_|jcg_|sb_secret_|xai-)[A-Za-z0-9_-]{8,}"), "[redacted key]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[redacted key]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|password|secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;&]{6,}"), r"\1[redacted]"),
    (re.compile(r"[A-Za-z0-9+/]{200,}={0,2}"), "[base64]"),
]


def add_secret(*values: str | None) -> None:
    """Values to blank out wherever they appear (the configured API keys)."""
    with _known_lock:
        _known.update(v for v in values if v and len(v) >= 8)


def redact(text: str) -> str:
    with _known_lock:
        known = sorted(_known, key=len, reverse=True)
    for value in known:
        if value in text:
            text = text.replace(value, "[redacted]")
    for pattern, replacement in PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# ---------- request ids ----------

@contextmanager
def request(request_id: str | None) -> Iterator[None]:
    token = _request.set(request_id)
    try:
        yield
    finally:
        _request.reset(token)


def current_request() -> str | None:
    return _request.get()


# ---------- formatting ----------

class RedactFilter(logging.Filter):
    """Renders the message (args included) and the traceback once, redacted, so no handler sees
    the raw values. Also stamps the request id."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "_redacted", False):
            record.msg = redact(record.getMessage())
            record.args = None
            if record.exc_info:
                record.exc_text = redact("".join(traceback.format_exception(*record.exc_info)).rstrip())
                record.exc_info = None
            elif record.exc_text:
                record.exc_text = redact(record.exc_text)
            record.request_id = getattr(record, "request_id", None) or current_request()
            record._redacted = True
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if request_id := getattr(record, "request_id", None):
            entry["request_id"] = request_id
        if fields := getattr(record, "fields", None):
            entry.update({k: v for k, v in fields.items() if k not in entry})
        if record.exc_text:
            entry["exc"] = record.exc_text
        return json.dumps(entry, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        request_id = getattr(record, "request_id", None)
        return line.replace(": ", f" [{request_id}]: ", 1) if request_id else line


def setup(file: str | Path | None = None, json_console: bool = False, console: bool = True,
          level: int = logging.INFO) -> None:
    """Replaces the root handlers: an optional rotating JSON file, and a console (text, or JSON
    with json_console). Every handler gets the redaction filter. Safe to call again."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_justcreate", False) or type(handler) is logging.StreamHandler:  # ours or basicConfig's
            root.removeHandler(handler)
    handlers: list[logging.Handler] = []
    if file:
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        rotating = logging.handlers.RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        rotating.setFormatter(JsonFormatter())
        handlers.append(rotating)
    if console and sys.stderr is not None:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(JsonFormatter() if json_console else TextFormatter())
        handlers.append(stream)
    for handler in handlers:
        handler.addFilter(RedactFilter())
        handler._justcreate = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)


# ---------- the viewer ----------

LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40, "critical": 50}


def read(path: str | Path, level: str = "info", request_id: str | None = None, search: str | None = None,
         limit: int = 200) -> list[dict]:
    """The newest `limit` entries of a JSON log (and its rotated files), oldest first, at `level` or
    above, optionally only one request's or those containing `search`. Lines that aren't JSON (an
    older text log) come back as {"msg": line}."""
    path = Path(path)
    floor = LEVELS.get(level.lower(), 20)
    needle = (search or "").lower()
    found: list[dict] = []
    files = [path] + [path.with_name(f"{path.name}.{n}") for n in range(1, 10)]
    for file in files:
        if not file.exists():
            continue
        lines = file.read_text("utf-8", errors="replace").splitlines()
        batch = []
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    raise ValueError
            except ValueError:
                entry = {"level": "info", "msg": line}
            if LEVELS.get(str(entry.get("level", "info")).lower(), 20) < floor:
                continue
            if request_id and entry.get("request_id") != request_id:
                continue
            if needle and needle not in json.dumps(entry, ensure_ascii=False).lower():
                continue
            batch.append(entry)
        found = batch + found  # rotated files are older
        if len(found) >= limit:
            break
    return found[-limit:]
