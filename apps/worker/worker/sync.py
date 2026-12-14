"""Sync service: takes captures from the browser extension (through the native messaging host)
and puts them in local storage, once each.

    sync = SyncService(store, settings, queue=queue, events=events)
    ack = sync.handle(message)          # a dict in, a dict out: the transport is not its business

A capture message:
    {"type": "capture", "id": "<the extension's own id for this item>",
     "image": {"data": "<base64>"} | {"url": "https://..."},    # bytes, or where to fetch them
     "board_id": "...",                                          # optional: else the Inbox
     "page_url": "...", "page_title": "...", "alt_text": "...", "captured_at": "<ISO 8601>",
     "measured": {...}}                                          # optional: the page's DOM values (measure.py)

Every message gets one ack, carrying the same id so the extension can drop it from its queue:
    {"type": "ack", "id": ..., "status": "saved" | "duplicate", "image_id": ...}
    {"type": "ack", "id": ..., "status": "rejected", "error": ...}   # never send this one again
    {"type": "ack", "id": ..., "status": "busy", "retry_after": s}  # keep it, send it later

Checks, in order: message size, shape (pydantic), image size, image type by its bytes (JPEG, PNG,
GIF, WebP, AVIF: no SVG or HTML), then SHA-256 → an image already stored is acked "duplicate"
with its id, so a resent item is harmless. A new image is announced on `events` as
{"type": "image.saved", "image": {...}} for the board to show it at once.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import queue as queue_mod
import socket
import threading
from datetime import datetime
from typing import Any, Callable, Literal
from urllib.parse import urljoin, urlparse, urlsplit

import anyio
import httpcore
import httpx
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .config import Settings
from .measure import from_dom
from .queue import PRIORITY_NORMAL, JobQueue
from .store import LocalStore, NotFound

log = logging.getLogger(__name__)
BUSY_RETRY_SECONDS = 30
MAX_REDIRECTS = 5
FETCH_TIMEOUT = httpx.Timeout(20.0, connect=10.0)


class Rejected(ValueError):
    """The message can never be stored as sent: the extension should drop it, not resend it."""


# ---------- message shape ----------

def _http_url(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("must be an http(s) URL")
    return value


def _one_line(value: str | None) -> str | None:
    """Page titles and alt text end up in prompts: one line, no control characters."""
    if value is None:
        return None
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return cleaned or None


class ImagePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: str | None = None  # base64
    url: str | None = Field(default=None, max_length=4096)

    @field_validator("url")
    @classmethod
    def _url(cls, v):
        return _http_url(v)

    @model_validator(mode="after")
    def _one_source(self):
        if bool(self.data) == bool(self.url):
            raise ValueError("give exactly one of image.data or image.url")
        return self


class CaptureMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")  # newer extensions may send more: not a reason to drop a capture
    type: Literal["capture"]
    id: str = Field(min_length=1, max_length=200)
    image: ImagePayload
    board_id: str | None = Field(default=None, max_length=100)
    page_url: str | None = Field(default=None, max_length=4096)
    page_title: str | None = Field(default=None, max_length=1000)
    alt_text: str | None = Field(default=None, max_length=2000)
    captured_at: datetime | None = None
    measured: Any = None  # the page's DOM measurements (extension ≥ Phase 11); kept only if valid

    @field_validator("page_url")
    @classmethod
    def _page_url(cls, v):
        return _http_url(v)

    @field_validator("page_title", "alt_text")
    @classmethod
    def _text(cls, v):
        return _one_line(v)


# ---------- image bytes ----------

def sniff(data: bytes) -> tuple[str, str] | None:
    """(extension, mime) from the file's first bytes, or None for anything we don't store."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if data[4:8] == b"ftyp":
        size = int.from_bytes(data[:4], "big")
        brands = [data[i:i + 4] for i in range(8, min(max(size, 16), len(data), 64), 4)]
        if b"avif" in brands or b"avis" in brands:
            return "avif", "image/avif"
    return None


def _dimensions(data: bytes) -> tuple[int | None, int | None]:
    try:
        with Image.open(io.BytesIO(data)) as im:  # reads the header only
            return im.size
    except Exception:  # noqa: BLE001 - AVIF without a plugin, an odd file: size stays unknown
        return None, None


def _public(host: str, port: int) -> str:
    """Refuses a host that resolves to any loopback, private, link-local or otherwise non-public
    address: a web page must not be able to point the app at the user's own network. Returns the
    first address, which is the one to connect to (see _PinnedBackend)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as err:
        raise Rejected(f"can't resolve {host}") from err
    if not infos:
        raise Rejected(f"can't resolve {host}")
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%")[0])
        if not address.is_global:
            raise Rejected("image URL points at a local or private address")
    return infos[0][4][0]


class _PinnedBackend(httpcore.SyncBackend):
    """Resolves and checks the name once, then connects to exactly that address: a name that
    answers a public address to the check and 127.0.0.1 to the connect (DNS rebinding) never
    reaches the user's machine. TLS still verifies the certificate against the name (httpcore
    passes the URL's host as SNI / server_hostname, not the address)."""

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        address = _public(host, port)
        return super().connect_tcp(address, port, timeout=timeout, local_address=local_address,
                                   socket_options=socket_options)


def _pinned_transport() -> httpx.HTTPTransport:
    transport = httpx.HTTPTransport()
    transport._pool._network_backend = _PinnedBackend()  # httpx has no public hook for this (0.28)
    return transport


def fetch_public(url: str, max_bytes: int, transport: httpx.BaseTransport | None = None) -> bytes:
    """GETs an image from a public address, following up to MAX_REDIRECTS redirects (each one
    checked again), reading at most `max_bytes`. The connection goes to the address that passed the
    check (_PinnedBackend), so DNS rebinding can't swap in a local one between check and connect."""
    with httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=False, headers={"Accept": "image/*"},
                      transport=transport or _pinned_transport()) as client:
        for _ in range(MAX_REDIRECTS + 1):
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise Rejected("image URL must be http(s)")
            _public(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
            with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                if response.status_code >= 400:
                    error = Rejected if 400 <= response.status_code < 500 and response.status_code != 429 else ConnectionError
                    raise error(f"image URL answered {response.status_code}")
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise Rejected(f"image is larger than {max_bytes // 1_000_000} MB")
                body = bytearray()
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) > max_bytes:
                        raise Rejected(f"image is larger than {max_bytes // 1_000_000} MB")
                return bytes(body)
        raise Rejected("image URL redirects too many times")


# ---------- events ----------

class Events:
    """In-process fan-out of store events to whoever listens (the board's live view). A listener
    that falls behind loses events rather than slowing captures down."""

    def __init__(self, backlog: int = 100):
        self.backlog = backlog
        self._lock = threading.Lock()
        self._listeners: list[queue_mod.Queue] = []

    def subscribe(self) -> queue_mod.Queue:
        q: queue_mod.Queue = queue_mod.Queue(self.backlog)
        with self._lock:
            self._listeners.append(q)
        return q

    def unsubscribe(self, q: queue_mod.Queue) -> None:
        with self._lock:
            if q in self._listeners:
                self._listeners.remove(q)

    def publish(self, event: dict) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for q in listeners:
            try:
                q.put_nowait(event)
            except queue_mod.Full:
                log.warning("event listener is behind: dropped %s", event.get("type"))


# ---------- the service ----------

class SyncService:
    def __init__(self, store: LocalStore, settings: Settings, *, queue: JobQueue | None = None,
                 events: Events | None = None, fetch: Callable[[str, int], bytes] = fetch_public,
                 analyze: bool = False, on_queued: Callable[[], None] | None = None):
        """analyze: queue an `analyze` job for every new image (the desktop app, whose own worker
        runs the pipeline on the local store); on_queued wakes that worker."""
        self.store = store
        self.analyze = analyze
        self.on_queued = on_queued
        self.max_image = settings.sync_max_image_bytes
        # base64 grows bytes by 4/3; the rest of a message is small text.
        self.max_message = self.max_image * 4 // 3 + 64_000
        self.queue = queue
        self.events = events or Events()
        self.fetch = fetch

    def handle(self, message: dict | str | bytes) -> dict:
        """One message in, one ack out. Never raises for a bad message: that is a "rejected" ack."""
        client_id = None
        try:
            if isinstance(message, (str, bytes)):
                if len(message) > self.max_message:
                    raise Rejected("message is too large")
                message = json.loads(message)
            if not isinstance(message, dict):
                raise Rejected("message must be a JSON object")
            client_id = message.get("id") if isinstance(message.get("id"), str) else None
            if message.get("type") != "capture":
                raise Rejected(f"unknown message type {str(message.get('type'))[:40]!r}")
            data = (message.get("image") or {}).get("data") if isinstance(message.get("image"), dict) else None
            if isinstance(data, str) and len(data) > self.max_message:
                raise Rejected(f"image is larger than {self.max_image // 1_000_000} MB")
            capture = CaptureMessage.model_validate(message)
            return self._capture(capture)
        except Rejected as err:
            return self._ack(client_id, "rejected", error=str(err))
        except ValidationError as err:
            first = err.errors()[0]
            where = ".".join(str(p) for p in first["loc"]) or "message"
            return self._ack(client_id, "rejected", error=f"{where}: {first['msg']}")
        except json.JSONDecodeError:
            return self._ack(client_id, "rejected", error="message is not JSON")
        except (ConnectionError, httpx.HTTPError) as err:  # the image's site is down: worth another try
            log.info("capture %s: fetching the image failed: %s", client_id, err)
            return self._ack(client_id, "busy", error="couldn't fetch the image", retry_after=BUSY_RETRY_SECONDS)
        except Exception:  # noqa: BLE001 - a disk or database problem: keep the item, try later
            log.exception("capture %s could not be stored", client_id)
            return self._ack(client_id, "busy", error="couldn't store the image", retry_after=BUSY_RETRY_SECONDS)

    def _capture(self, capture: CaptureMessage) -> dict:
        if self.queue is not None and not self.queue.accepting(PRIORITY_NORMAL):
            # Backpressure: the extension keeps the item queued and sends it again later.
            return self._ack(capture.id, "busy", error="too much work queued", retry_after=BUSY_RETRY_SECONDS)
        data = self._bytes(capture.image)
        if not data:
            raise Rejected("image is empty")
        if len(data) > self.max_image:
            raise Rejected(f"image is larger than {self.max_image // 1_000_000} MB")
        kind = sniff(data)
        if kind is None:
            raise Rejected("not a JPEG, PNG, GIF, WebP or AVIF image")
        sha = hashlib.sha256(data).hexdigest()
        if existing := self.store.image_by_hash(sha):
            return self._ack(capture.id, "duplicate", image_id=existing["id"])
        width, height = _dimensions(data)
        # Malformed measurements cost the capture nothing: the image is kept, the values dropped.
        measured = from_dom(capture.measured) if capture.measured is not None else None
        try:
            image, created = self.store.add_image(
                data, sha, *kind, board_id=capture.board_id, width=width, height=height,
                source_url=capture.image.url, page_url=capture.page_url, page_title=capture.page_title,
                alt_text=capture.alt_text, captured_at=capture.captured_at.isoformat() if capture.captured_at else None,
                measured=measured.model_dump() if measured else None)
        except NotFound as err:
            raise Rejected(str(err)) from err
        if not created:
            return self._ack(capture.id, "duplicate", image_id=image["id"])
        self.events.publish({"type": "image.saved", "board_id": image["board_id"], "image": image})
        if self.analyze and self.queue is not None:
            from .localdb import LOCAL_USER
            from .queue import QueueFull

            try:
                self.queue.enqueue(LOCAL_USER, "analyze", reference_id=image["id"], priority=PRIORITY_NORMAL)
                if self.on_queued:
                    self.on_queued()
            except QueueFull:  # the image is saved; the app's start-up sweep queues it later
                log.warning("queue full: analysis of %s not queued yet", image["id"])
        return self._ack(capture.id, "saved", image_id=image["id"])

    def _bytes(self, payload: ImagePayload) -> bytes:
        if payload.data:
            try:
                return base64.b64decode(payload.data, validate=True)
            except (binascii.Error, ValueError) as err:
                raise Rejected("image.data is not base64") from err
        return self.fetch(payload.url, self.max_image)

    @staticmethod
    def _ack(client_id: str | None, status: str, **extra: Any) -> dict:
        return {"type": "ack", "id": client_id, "status": status, **extra}


# ---------- HTTP (inside `serve`, when LOCAL_STORE=1) ----------

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SYNC_HEADER = "x-justcreate-sync"
KEEPALIVE_SECONDS = 15.0


def mount(app: Any, sync: SyncService, keepalive: float = KEEPALIVE_SECONDS, token: str | None = None) -> None:
    """POST /sync (one capture message → its ack) and GET /events (store events, server-sent).

    For this machine only: the Host header must be a loopback name (a page that rebinds its own
    domain to 127.0.0.1 still sends its domain), and /sync needs the X-JustCreate-Sync: 1 header,
    which a web page can't add to a cross-origin request without a CORS preflight this app never
    answers. The native messaging host (Phase 7) is what calls it. With `token` (the desktop app: a
    random value per run, written to app.json for the host) the header must carry that token instead
    of "1", so only something that can read the user's files can post captures."""
    def local_only(request: Request) -> None:
        host = urlsplit("//" + (request.headers.get("host") or "")).hostname
        if host not in LOOPBACK_HOSTS:
            raise HTTPException(403, "local requests only")

    @app.post("/sync")
    async def sync_capture(request: Request) -> dict:
        local_only(request)
        sent = (request.headers.get(SYNC_HEADER) or "").encode("latin-1", "replace")
        if not hmac.compare_digest(sent, (token or "1").encode("utf-8")):
            raise HTTPException(403, f"missing {SYNC_HEADER} header")
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > sync.max_message:
            return sync._ack(None, "rejected", error="message is too large")
        body = bytearray()
        async for chunk in request.stream():  # no Content-Length (chunked): still capped
            body += chunk
            if len(body) > sync.max_message:
                return sync._ack(None, "rejected", error="message is too large")
        return await anyio.to_thread.run_sync(sync.handle, bytes(body))

    @app.get("/events")
    def stream_events(request: Request) -> StreamingResponse:
        local_only(request)
        listener = sync.events.subscribe()

        def stream():
            try:
                yield ": connected\n\n"
                while True:
                    try:
                        event = listener.get(timeout=keepalive)
                    except queue_mod.Empty:
                        yield ": keep-alive\n\n"  # also how a closed connection gets noticed
                        continue
                    yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
            finally:
                sync.events.unsubscribe(listener)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
