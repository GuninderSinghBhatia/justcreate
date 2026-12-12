"""The capture path end to end: native host process (started per connection, like Chrome does) →
desktop app process → library on disk. Covers the spec's integration cases: app closed, reopened,
duplicate image, large image; plus a crashed app (stale app.json), the app's own size limit, and a
caller that isn't our extension. The browser half (the built extension driving the host) is
e2e/browser/capture.mjs.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os

from conftest import host_session

CHUNK = 3 * 128 * 1024  # worker/native_host.py CHUNK_BYTES, apps/extension/lib/native/protocol.ts
HELLO = {"type": "hello", "protocol": 1, "extension_version": "0.1.0"}


def image(megabytes: float, seed: int = 0) -> bytes:
    """A real PNG followed by random bytes (readers stop at IEND; the app checks type by the header)."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (seed % 256, 90, 200)).save(buf, "PNG")
    return buf.getvalue() + os.urandom(int(megabytes * 1_000_000))


def chunked(capture_id: str, data: bytes) -> list[dict]:
    parts = [data[i:i + CHUNK] for i in range(0, len(data), CHUNK)]
    msgs = [{"type": "chunk", "id": capture_id, "index": i, "count": len(parts), "data": base64.b64encode(p).decode()}
            for i, p in enumerate(parts)]
    header = {"chunks": len(parts), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return [*msgs, capture(capture_id, header)]


def capture(capture_id: str, image_field: dict, **extra) -> dict:
    return {"type": "capture", "id": capture_id, "image": image_field, "page_url": "https://example.com/gallery",
            "page_title": "Gallery", "alt_text": "a test image", "captured_at": "2026-12-12T10:00:00Z", **extra}


def inline(capture_id: str, data: bytes) -> dict:
    return capture(capture_id, {"data": base64.b64encode(data).decode()})


def stored(app, data: bytes) -> bool:
    path = app.library / f"{hashlib.sha256(data).hexdigest()}.png"
    return path.exists() and path.read_bytes() == data


def test_app_closed_then_reopened_then_duplicate_across_restart(desktop):
    big = image(8)  # ~22 chunks, each under the browser's message limit

    # App closed: the host says so and asks the extension to keep the capture.
    code, (hello, ack) = host_session(desktop.home, [HELLO, *chunked("c1", big)])
    assert code == 0 and hello["app_running"] is False
    assert ack["status"] == "busy" and ack["retry_after"] > 0

    # App opened: the same capture, sent again, is stored byte for byte.
    desktop.start()
    code, (hello, ack) = host_session(desktop.home, [HELLO, *chunked("c1", big)])
    assert hello["app_running"] is True
    assert ack["status"] == "saved", ack
    assert stored(desktop, big)

    # App restarted: the library and its index survive; the same bytes are a duplicate, same id.
    desktop.restart()
    code, (_, dup) = host_session(desktop.home, [HELLO, *chunked("c2", big)])
    assert dup["status"] == "duplicate" and dup["image_id"] == ack["image_id"]
    assert len(list(desktop.library.iterdir())) == 1


def test_crashed_app_leaves_a_stale_app_json_and_captures_wait(desktop):
    desktop.start()
    desktop.stop(keep_app_json=True)
    assert (desktop.home / "app.json").exists()
    code, (hello, ack) = host_session(desktop.home, [HELLO, inline("c3", image(0.01, 3))])
    assert ack["status"] == "busy", "a dead app behind a stale app.json means wait, not drop"
    desktop.start()  # a new run replaces app.json
    code, (_, ack) = host_session(desktop.home, [HELLO, inline("c3", image(0.01, 4))])
    assert ack["status"] == "saved"


def test_many_captures_in_one_connection(desktop):
    desktop.start()
    images = [image(0.3, n) for n in range(6)]
    messages = [HELLO]
    for n, data in enumerate(images):
        messages += chunked(f"m{n}", data) if n % 2 else [inline(f"m{n}", data)]
    code, replies = host_session(desktop.home, messages)
    acks = replies[1:]
    assert [a["id"] for a in acks] == [f"m{n}" for n in range(6)]
    assert all(a["status"] == "saved" for a in acks), acks
    assert all(stored(desktop, d) for d in images)


def test_the_app_enforces_its_own_size_limit(desktop):
    desktop.extra_env["SYNC_MAX_IMAGE_MB"] = "2"  # the host allows 50 MB; the app refuses past 2
    desktop.start()
    code, (_, ack) = host_session(desktop.home, [HELLO, *chunked("big", image(3))])
    assert ack["status"] == "rejected", ack
    assert not any(desktop.library.iterdir()) if desktop.library.exists() else True


def test_a_caller_that_is_not_our_extension_is_refused(desktop):
    desktop.start()
    code, replies = host_session(desktop.home, [HELLO, inline("x", image(0.01))],
                                 origin="chrome-extension://" + "p" * 32 + "/")
    assert code != 0 and replies == []
