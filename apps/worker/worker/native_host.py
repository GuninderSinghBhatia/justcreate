"""The native messaging host: what Chrome / Edge start when the extension calls
`chrome.runtime.connectNative("com.justcreate.app")`.

It is a thin bridge. The browser speaks length-prefixed JSON on stdin/stdout (4-byte native-order
length, then UTF-8 JSON); the host answers the handshake itself, puts chunked images back together,
and passes each capture to the running desktop app's sync service (POST /sync on loopback, the port
and a per-run token read from <JUSTCREATE_HOME>/app.json). The wire protocol is written out in
apps/extension/lib/native/protocol.ts.

The app not running is a normal state, not an error: every capture is then acked "busy", the
extension keeps it in its offline queue and sends it again later. Resending is always safe because
the sync service dedupes by SHA-256.

Tools: {"type": "tool", "id", "tool": "color" | "font", "image": {...}, "region"?} (the extension's
"Colors" / "Find font" menu items) goes to the app's POST /tools/<tool> (worker/tools_api.py) the
same way, chunks and all; the answer is {"type": "tool_result", "id", "result"} or {..., "error"}.

Start the app: {"type": "start_app", "id"} (the popup's "Start the app" button, and the first run
after install) launches the installed app in the background when it isn't answering, waits until it
answers /health (up to START_WAIT seconds) and replies {"type": "start_app_result", "id", "ok",
"error"?}. `app_running` in the hello reply is that same /health check, not just app.json existing
(a crashed app leaves its app.json behind).

{"type": "status", "id"} → {"type": "status_result", "id", "app_running"}: the same check on a
connection that is already open (the popup asks each time it opens).

Only our extension may talk to it: the browser checks the manifest's allowed_origins, and the host
checks the caller's origin (its first argument) again against the same list.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import math
import os
import re
import struct
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any, BinaryIO, Callable

import httpx

from .version import APP_VERSION, MIN_EXTENSION_VERSION, PROTOCOL_MAX, PROTOCOL_MIN

log = logging.getLogger("worker.native_host")

CHUNK_BYTES = 3 * 128 * 1024  # protocol.ts CHUNK_BYTES: raw bytes per chunk (a multiple of 3)
CHUNK_B64 = CHUNK_BYTES // 3 * 4  # its base64 length
MAX_INBOUND = 4 * 1024 * 1024  # largest message read from the browser (a chunk is ~0.5 MB)
MAX_OUTBOUND = 1024 * 1024  # the browser drops host → extension messages over 1 MB
MAX_PENDING = 4  # captures whose chunks are being collected at once (normally one)
DEFAULT_MAX_IMAGE = 50_000_000  # SYNC_MAX_IMAGE_MB default; the app checks its own limit again
APP_DOWN_RETRY = 30  # seconds: the app is closed or not answering
LOST_CHUNKS_RETRY = 5  # seconds: the capture arrived without all its chunks (host restarted)
SYNC_TIMEOUT = httpx.Timeout(60.0, connect=2.0)
TOOL_TIMEOUT = httpx.Timeout(120.0, connect=2.0)  # OCR of a big screenshot on a slow CPU
TOOLS = ("color", "font")
START_WAIT = 45.0  # seconds the host waits for a started app to answer /health
APP_FILE = "app.json"
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")


# ---------- app discovery (written by the desktop app, read here) ----------

def home_dir() -> Path:
    return Path(os.environ.get("JUSTCREATE_HOME") or Path.home() / "JustCreate").expanduser()


def read_app_info(home: Path | None = None) -> dict | None:
    """{"port", "token", "pid", "version"} of the running app, or None when it isn't running."""
    try:
        info = json.loads((Path(home or home_dir()) / APP_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or not isinstance(info.get("port"), int) or not isinstance(info.get("token"), str):
        return None
    return info


def app_answering(home: Path | None = None, timeout: float = 1.0) -> bool:
    """The app in app.json answers /health (it may have crashed and left app.json behind)."""
    info = read_app_info(home)
    if info is None:
        return False
    try:
        response = httpx.get(f"http://127.0.0.1:{info['port']}/health", timeout=timeout, trust_env=False)
        return response.status_code == 200 and response.json().get("ok") is True
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def app_command() -> list[str] | None:
    """How to start the app in the background: the installed executable beside this host, or this
    checkout's `python -m worker app` in development. None when neither exists."""
    from .install import frozen, installed_paths

    if frozen():
        app = installed_paths()[1]
        return [str(app), "--background"] if app.exists() else None
    return [sys.executable, "-m", "worker", "app", "--background"]


def launch(command: list[str]) -> None:
    """Starts the app detached from this host: its own process group, no console, and never our
    stdin/stdout (they are the browser's message pipe)."""
    import subprocess

    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                              "stderr": subprocess.DEVNULL, "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.CREATE_NO_WINDOW)
    else:
        kwargs["start_new_session"] = True
    if not getattr(sys, "frozen", False):
        kwargs["cwd"] = str(Path(__file__).resolve().parent.parent)  # apps/worker: `-m worker` resolves
    subprocess.Popen(command, **kwargs)  # noqa: S603 - our own executable, fixed arguments


def start_app(*, answering: Callable[[], bool] = app_answering, command: Callable[[], list[str] | None] = app_command,
              run: Callable[[list[str]], None] = launch, wait: float = START_WAIT,
              sleep: Callable[[float], None] | None = None) -> tuple[bool, str | None]:
    """(ok, error): the app answers afterwards. Does nothing when it already does."""
    import time

    if answering():
        return True, None
    cmd = command()
    if cmd is None:
        return False, "The JustCreate app isn't installed here."
    try:
        run(cmd)
    except OSError as err:
        log.warning("couldn't start the app: %s", err)
        return False, "The JustCreate app couldn't be started."
    pause = sleep or time.sleep
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        pause(0.5)
        if answering():
            return True, None
    return False, "The JustCreate app was started but isn't answering yet."


# ---------- framing ----------

class StreamClosed(Exception):
    pass


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        part = stream.read(n - len(buf))
        if not part:
            raise StreamClosed
        buf += part
    return bytes(buf)


def read_message(stream: BinaryIO, limit: int = MAX_INBOUND) -> Any | None:
    """The next message, or None for one that was too large or not JSON (it is skipped).
    Raises StreamClosed when the browser closes the pipe (the extension disconnected)."""
    (length,) = struct.unpack("=I", _read_exact(stream, 4))
    if length > limit:
        remaining = length
        while remaining:  # skip it, so the next length prefix is read from the right place
            remaining -= len(_read_exact(stream, min(remaining, 1 << 16)))
        log.warning("skipped a %d-byte message (limit %d)", length, limit)
        return None
    try:
        return json.loads(_read_exact(stream, length).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        log.warning("skipped a message that is not JSON")
        return None


def write_message(stream: BinaryIO, message: dict) -> None:
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_OUTBOUND:  # never happens with acks; keep the pipe valid if it ever did
        body = json.dumps({"type": message.get("type"), "id": message.get("id"), "status": "busy",
                           "error": "reply too large", "retry_after": APP_DOWN_RETRY}).encode("utf-8")
    stream.write(struct.pack("=I", len(body)) + body)
    stream.flush()


# ---------- forwarding to the app ----------

def forward_to_app(message: dict, *, home: Path | None = None, client: httpx.Client | None = None) -> dict:
    """POST one capture to the running app's sync service; its ack, or "busy" when it isn't there."""
    capture_id = message.get("id")
    info = read_app_info(home)
    if info is None:
        return busy(capture_id, "app_not_running", APP_DOWN_RETRY)
    url = f"http://127.0.0.1:{info['port']}/sync"
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    headers = {"content-type": "application/json", "x-justcreate-sync": info["token"]}
    try:
        if client is not None:
            response = client.post(url, content=body, headers=headers)
        else:
            with httpx.Client(timeout=SYNC_TIMEOUT, trust_env=False) as one:
                response = one.post(url, content=body, headers=headers)
    except httpx.HTTPError as err:  # closed without removing app.json, or busy past the timeout
        log.info("app not reachable on port %s: %s", info["port"], type(err).__name__)
        return busy(capture_id, "app_not_running", APP_DOWN_RETRY)
    if response.status_code != 200:  # 403: app.json is from an earlier run (another token)
        log.info("app answered %s", response.status_code)
        return busy(capture_id, "app_not_ready", APP_DOWN_RETRY)
    try:
        ack = response.json()
    except ValueError:
        return busy(capture_id, "app_not_ready", APP_DOWN_RETRY)
    if not isinstance(ack, dict) or not isinstance(ack.get("status"), str):
        return busy(capture_id, "app_not_ready", APP_DOWN_RETRY)
    ack["type"] = "ack"
    ack["id"] = capture_id  # the app may not have read an id from a message it rejected
    return ack


def forward_tool(message: dict, *, home: Path | None = None, client: httpx.Client | None = None) -> dict:
    """POST one tool request to the running app; its tool_result."""
    request_id, name = message.get("id"), message.get("tool")
    info = read_app_info(home)
    if info is None:
        return tool_error(request_id, "The JustCreate app isn't running. Open it, then try again.")
    image = message.get("image") or {}
    body: dict[str, Any] = {"image": image.get("data") if isinstance(image, dict) else None}
    if isinstance(message.get("region"), list):
        body["region"] = message["region"]
    if isinstance(message.get("dom"), dict):
        body["dom"] = message["dom"]
    url = f"http://127.0.0.1:{info['port']}/tools/{name}"
    data = json.dumps(body, separators=(",", ":")).encode("utf-8")
    headers = {"content-type": "application/json", "x-justcreate-sync": info["token"]}
    try:
        if client is not None:
            response = client.post(url, content=data, headers=headers)
        else:
            with httpx.Client(timeout=TOOL_TIMEOUT, trust_env=False) as one:
                response = one.post(url, content=data, headers=headers)
    except httpx.HTTPError as err:
        log.info("app not reachable for a tool: %s", type(err).__name__)
        return tool_error(request_id, "The JustCreate app isn't answering. Open it, then try again.")
    try:
        result = response.json()
    except ValueError:
        result = None
    if response.status_code == 404:
        return tool_error(request_id, "Update the JustCreate app to use this tool.")
    if response.status_code != 200 or not isinstance(result, dict):
        error = result.get("error") if isinstance(result, dict) else None
        return tool_error(request_id, str(error or f"The app answered {response.status_code}.")[:300])
    return {"type": "tool_result", "id": request_id, "result": result}


def tool_error(request_id: Any, error: str) -> dict:
    return {"type": "tool_result", "id": request_id, "error": error}


def busy(capture_id: Any, error: str, retry_after: int) -> dict:
    return {"type": "ack", "id": capture_id, "status": "busy", "error": error, "retry_after": retry_after}


def rejected(capture_id: Any, error: str) -> dict:
    return {"type": "ack", "id": capture_id, "status": "rejected", "error": error}


# ---------- the protocol ----------

class Host:
    """Answers one connection's messages. `forward` takes a capture with inline image data (chunks
    already joined) and returns its ack."""

    def __init__(self, forward: Callable[[dict], dict] = forward_to_app, *,
                 app_running: Callable[[], bool] = app_answering,
                 max_image: int = DEFAULT_MAX_IMAGE, tool: Callable[[dict], dict] = forward_tool,
                 starter: Callable[[], tuple[bool, str | None]] = start_app):
        self.forward = forward
        self.starter = starter
        self.forward_tool = tool
        self.app_running = app_running
        self.max_chunks = math.ceil(max_image / CHUNK_BYTES)
        self.max_image = max_image
        self.pending: OrderedDict[str, dict] = OrderedDict()  # capture id → {"count", "parts"}

    def handle(self, message: Any) -> dict | None:
        """The reply to send, or None (chunks get none)."""
        if not isinstance(message, dict):
            return None
        kind = message.get("type")
        if kind == "hello":
            return self.hello(message)
        if kind == "chunk":
            self.chunk(message)
            return None
        capture_id = message.get("id") if isinstance(message.get("id"), str) else None
        if kind == "capture":
            return self.capture(message, capture_id)
        if kind == "tool":
            return self.tool(message, capture_id)
        if kind == "status":  # the popup asks again on an open connection: is the app up now?
            return {"type": "status_result", "id": capture_id, "app_running": bool(self.app_running())}
        if kind == "start_app":
            ok, error = self.starter()
            reply: dict[str, Any] = {"type": "start_app_result", "id": capture_id, "ok": ok}
            if error:
                reply["error"] = error
            return reply
        return rejected(capture_id, f"unknown message type {str(kind)[:40]!r}")

    def hello(self, message: dict) -> dict:
        reply = {"type": "hello", "app_version": APP_VERSION,
                 "protocol": {"min": PROTOCOL_MIN, "max": PROTOCOL_MAX},
                 "min_extension_version": MIN_EXTENSION_VERSION,
                 "app_running": bool(self.app_running())}
        protocol = message.get("protocol")
        if isinstance(protocol, int) and protocol > PROTOCOL_MAX:
            reply["error"] = "update_app"
        elif isinstance(protocol, int) and protocol < PROTOCOL_MIN:
            reply["error"] = "update_extension"
        return reply

    def chunk(self, message: dict) -> None:
        capture_id, index, count, data = (message.get(k) for k in ("id", "index", "count", "data"))
        if not (isinstance(capture_id, str) and _ID.match(capture_id) and isinstance(index, int)
                and isinstance(count, int) and 0 < count <= self.max_chunks and 0 <= index < count
                and isinstance(data, str) and len(data) <= CHUNK_B64):
            log.warning("dropped a malformed chunk")  # its capture then fails the size/sha256 check
            return
        state = self.pending.get(capture_id)
        if state is None or state["count"] != count:
            state = {"count": count, "parts": {}}
            self.pending[capture_id] = state
        self.pending.move_to_end(capture_id)
        state["parts"][index] = data
        while len(self.pending) > MAX_PENDING:
            dropped, _ = self.pending.popitem(last=False)
            log.info("dropped unfinished chunks of %s", dropped)

    def capture(self, message: dict, capture_id: str | None) -> dict:
        image = message.get("image")
        if isinstance(image, dict) and "chunks" in image:
            joined = self._join(image, capture_id)
            if isinstance(joined, dict):
                return joined  # an ack: chunks missing or wrong
            message = {**message, "image": {"data": joined}}
        try:
            return self.forward(message)
        except Exception:  # noqa: BLE001 - never let one capture end the connection
            log.exception("capture %s: forwarding failed", capture_id)
            return busy(capture_id, "host_error", APP_DOWN_RETRY)

    def tool(self, message: dict, request_id: str | None) -> dict:
        if message.get("tool") not in TOOLS:
            return tool_error(request_id, "unknown tool")
        image = message.get("image")
        if isinstance(image, dict) and "chunks" in image:
            joined = self._join(image, request_id)
            if isinstance(joined, dict):  # an ack: chunks missing or wrong
                return tool_error(request_id, joined.get("error") or "image chunks missing")
            message = {**message, "image": {"data": joined}}
        if not (isinstance(message.get("image"), dict) and isinstance(message["image"].get("data"), str)):
            return tool_error(request_id, "send the image's bytes")
        try:
            return self.forward_tool(message)
        except Exception:  # noqa: BLE001
            log.exception("tool %s: forwarding failed", request_id)
            return tool_error(request_id, "The JustCreate app couldn't run the tool.")

    def _join(self, image: dict, capture_id: str | None) -> str | dict:
        count, size, sha = image.get("chunks"), image.get("size"), image.get("sha256")
        if not (isinstance(count, int) and 0 < count <= self.max_chunks and isinstance(size, int)
                and 0 < size <= self.max_image and isinstance(sha, str) and _SHA.match(sha)):
            return rejected(capture_id, "image.chunks: bad chunk header")
        state = self.pending.pop(capture_id, None) if capture_id else None
        if state is None or state["count"] != count or len(state["parts"]) != count:
            # The host (or browser) restarted between the chunks and the capture: send it all again.
            return busy(capture_id, "chunks_missing", LOST_CHUNKS_RETRY)
        joined = "".join(state["parts"][i] for i in range(count))
        try:
            data = base64.b64decode(joined, validate=True)
        except (binascii.Error, ValueError):
            return rejected(capture_id, "image chunks are not base64")
        if len(data) != size or hashlib.sha256(data).hexdigest() != sha:
            return rejected(capture_id, "image chunks don't match their size / sha256")
        return joined


# ---------- entry point ----------

def caller_origin(argv: list[str]) -> str | None:
    """Chrome / Edge pass the caller's origin first ("chrome-extension://<id>/"); on Windows a
    --parent-window=<n> argument follows."""
    return next((a for a in argv if a.startswith("chrome-extension://")), None)


def origin_allowed(origin: str | None, extension_ids: list[str]) -> bool:
    if not origin:
        return False
    ext_id = origin.removeprefix("chrome-extension://").rstrip("/")
    return ext_id in extension_ids


def run(argv: list[str] | None = None, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None,
        host: Host | None = None, extension_ids: list[str] | None = None) -> int:
    from .install import extension_ids as configured_ids

    argv = sys.argv[1:] if argv is None else argv
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    if stdout is getattr(sys.stdout, "buffer", None):
        sys.stdout = sys.stderr  # a stray print would corrupt the framing: only messages go to stdout
    ids = configured_ids() if extension_ids is None else extension_ids
    origin = caller_origin(argv)
    if not origin_allowed(origin, ids):
        log.error("refused caller %r: not one of the allowed extension ids", origin)
        return 1
    host = host or Host(max_image=_max_image())
    while True:
        try:
            message = read_message(stdin)
        except StreamClosed:
            return 0
        reply = host.handle(message)
        if reply is not None:
            write_message(stdout, reply)


def _max_image() -> int:
    try:
        return int(float(os.environ.get("SYNC_MAX_IMAGE_MB", "50")) * 1_000_000)
    except ValueError:
        return DEFAULT_MAX_IMAGE


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(run())


if __name__ == "__main__":  # development launcher (install.dev_launcher): skips the worker's heavy imports
    main()
