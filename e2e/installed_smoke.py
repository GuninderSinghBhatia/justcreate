"""Smoke test of an installed JustCreate, run on a clean machine right after the installer.

    python e2e/installed_smoke.py --host "<install dir>/justcreate-host(.exe)" [--home ~/JustCreate]

Standard library only. It checks what the installer was supposed to leave running:
  1. the desktop app started on its own (app.json written, /health answers);
  2. the installed native host speaks the protocol: hello, a capture saved into the library, the
     same capture again reported as a duplicate;
  3. the host refuses a caller that isn't the configured extension.

The host is started the way the browser starts it (origin argument, length-prefixed JSON on stdin).
The extension id comes from CHROME_EXTENSION_ID; without one a test id is allowed through
JUSTCREATE_EXTENSION_IDS for this run only. Exit code 0 = everything passed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import struct
import subprocess
import sys
import time
import urllib.request
import zlib
from pathlib import Path

TEST_ID = "abcdefghijklmnopabcdefghijklmnop"


def png(seed: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    w, h = 32, 24
    raw = b"".join(b"\0" + bytes((seed + x + y) % 256 for x in range(w * 3)) for y in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def frame(message: dict) -> bytes:
    body = json.dumps(message).encode()
    return struct.pack("=I", len(body)) + body


def unframe(data: bytes) -> list[dict]:
    out, at = [], 0
    while at + 4 <= len(data):
        (n,) = struct.unpack("=I", data[at:at + 4])
        out.append(json.loads(data[at + 4:at + 4 + n]))
        at += 4 + n
    return out


def talk(host: str, origin: str, messages: list[dict], env: dict) -> tuple[int, list[dict]]:
    proc = subprocess.run([host, origin, "--parent-window=0"], input=b"".join(frame(m) for m in messages),
                          capture_output=True, env=env, timeout=120)
    return proc.returncode, unframe(proc.stdout)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True)
    parser.add_argument("--home", default=str(Path.home() / "JustCreate"))
    parser.add_argument("--wait", type=float, default=90, help="seconds to wait for the app to start")
    args = parser.parse_args()
    args.host = str(Path(args.host).resolve())
    home = Path(args.home)
    failures: list[str] = []

    def check(name: str, ok: bool, extra: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'} {name} {extra}".rstrip(), flush=True)
        if not ok:
            failures.append(name)

    # 1. The app is running.
    info = None
    end = time.monotonic() + args.wait
    while time.monotonic() < end and info is None:
        try:
            info = json.loads((home / "app.json").read_text("utf-8"))
            with urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/health", timeout=3) as r:
                health = json.loads(r.read())
        except (OSError, ValueError, KeyError):
            info = None
            time.sleep(1)
    check("the app started after install and answers /health", info is not None,
          f"(version {health.get('version')})" if info else "")
    if info is None:
        return 1

    # 2. The installed host delivers captures to it.
    ext_id = os.environ.get("CHROME_EXTENSION_ID") or TEST_ID
    env = dict(os.environ)
    if not os.environ.get("CHROME_EXTENSION_ID"):
        env["JUSTCREATE_EXTENSION_IDS"] = TEST_ID
    origin = f"chrome-extension://{ext_id}/"
    data = png(int(time.time()) % 200)
    cap = {"type": "capture", "image": {"data": base64.b64encode(data).decode()}, "page_url": "https://example.com/",
           "page_title": "Installed smoke test", "captured_at": "2026-12-12T10:00:00Z"}
    code, replies = talk(args.host, origin, [{"type": "hello", "protocol": 1, "extension_version": "0.1.0"},
                                             {**cap, "id": "smoke-1"}, {**cap, "id": "smoke-2"}], env)
    hello = replies[0] if replies else {}
    check("host answers hello and sees the app", hello.get("type") == "hello" and hello.get("app_running") is True,
          json.dumps(hello))
    acks = {r.get("id"): r for r in replies[1:]}
    check("a capture is saved", acks.get("smoke-1", {}).get("status") == "saved", json.dumps(acks.get("smoke-1")))
    check("the same capture again is a duplicate", acks.get("smoke-2", {}).get("status") == "duplicate",
          json.dumps(acks.get("smoke-2")))
    stored = home / "library" / f"{hashlib.sha256(data).hexdigest()}.png"
    check("the image is in the library byte for byte", stored.exists() and stored.read_bytes() == data, str(stored))

    # 3. Another extension is refused.
    code, replies = talk(args.host, "chrome-extension://" + "p" * 32 + "/", [{"type": "hello", "protocol": 1}], env)
    check("a caller that isn't our extension is refused", code != 0 and not replies, f"exit {code}")

    print(f"{'all passed' if not failures else str(len(failures)) + ' failed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
