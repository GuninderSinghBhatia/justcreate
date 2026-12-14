"""Native messaging host (Phase 7): framing, handshake, chunk reassembly, forwarding to the app, and a
real host process talking to a real desktop app server."""

import base64
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from worker import native_host as nh
from worker.version import APP_VERSION

EXT = "abcdefghijklmnopabcdefghijklmnop"
ORIGIN = f"chrome-extension://{EXT}/"
WORKER_DIR = Path(__file__).resolve().parents[1]


def frame(message) -> bytes:
    body = json.dumps(message).encode()
    return struct.pack("=I", len(body)) + body


def unframe(data: bytes) -> list[dict]:
    out, stream = [], io.BytesIO(data)
    while True:
        try:
            out.append(nh.read_message(stream))
        except nh.StreamClosed:
            return out


def png_bytes(size=(40, 30), color=(10, 120, 200)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def chunks_of(capture_id: str, data: bytes, chunk=nh.CHUNK_BYTES) -> tuple[list[dict], dict]:
    parts = [data[i:i + chunk] for i in range(0, len(data), chunk)]
    msgs = [{"type": "chunk", "id": capture_id, "index": i, "count": len(parts),
             "data": base64.b64encode(p).decode()} for i, p in enumerate(parts)]
    header = {"chunks": len(parts), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return msgs, header


def capture(capture_id="c1", image=None, **extra) -> dict:
    return {"type": "capture", "id": capture_id, "image": image or {"url": "https://example.com/a.png"},
            "page_url": "https://example.com/", "captured_at": "2026-12-12T10:00:00Z", **extra}


class Recorder:
    def __init__(self, ack=None):
        self.sent: list[dict] = []
        self.ack = ack

    def __call__(self, message):
        self.sent.append(message)
        return self.ack or {"type": "ack", "id": message["id"], "status": "saved", "image_id": "img-1"}


# ---------- framing ----------

def test_framing_round_trip_and_oversized_messages_are_skipped():
    stream = io.BytesIO(frame({"type": "x" * 50}) + frame({"type": "hello"}))
    assert nh.read_message(stream, limit=20) is None  # skipped whole…
    assert nh.read_message(stream, limit=20) == {"type": "hello"}  # …so the next one still reads
    with pytest.raises(nh.StreamClosed):
        nh.read_message(stream)


def test_a_message_that_is_not_json_is_skipped():
    stream = io.BytesIO(struct.pack("=I", 3) + b"{{{" + frame({"ok": 1}))
    assert nh.read_message(stream) is None
    assert nh.read_message(stream) == {"ok": 1}


def test_a_truncated_message_is_end_of_stream():
    with pytest.raises(nh.StreamClosed):
        nh.read_message(io.BytesIO(struct.pack("=I", 10) + b"abc"))


def test_replies_never_exceed_the_browser_limit():
    out = io.BytesIO()
    nh.write_message(out, {"type": "ack", "id": "c1", "status": "rejected", "error": "x" * (nh.MAX_OUTBOUND + 10)})
    (reply,) = unframe(out.getvalue())
    assert reply["status"] == "busy" and reply["id"] == "c1"


# ---------- handshake ----------

def test_hello_reports_version_range_and_whether_the_app_runs():
    host = nh.Host(Recorder(), app_running=lambda: False)
    reply = host.handle({"type": "hello", "protocol": 1, "extension_version": "0.1.0"})
    assert reply["app_version"] == APP_VERSION
    assert reply["protocol"] == {"min": 1, "max": 1}
    assert reply["min_extension_version"] and reply["app_running"] is False
    assert "error" not in reply


def test_hello_from_a_newer_or_older_protocol_says_who_must_update():
    host = nh.Host(Recorder(), app_running=lambda: True)
    assert host.handle({"type": "hello", "protocol": 99})["error"] == "update_app"
    assert host.handle({"type": "hello", "protocol": 0})["error"] == "update_extension"


# ---------- captures and chunks ----------

def test_an_inline_capture_is_forwarded_as_is():
    rec = Recorder()
    ack = nh.Host(rec).handle(capture(image={"data": "aGk="}))
    assert ack["status"] == "saved" and rec.sent[0]["image"] == {"data": "aGk="}


def test_chunks_are_joined_and_checked_before_forwarding():
    rec = Recorder()
    host = nh.Host(rec)
    data = os.urandom(nh.CHUNK_BYTES * 2 + 1234)
    msgs, header = chunks_of("big", data)
    for m in reversed(msgs):  # order of arrival doesn't matter, the index does
        assert host.handle(m) is None
    ack = host.handle(capture("big", image=header))
    assert ack["status"] == "saved"
    assert base64.b64decode(rec.sent[0]["image"]["data"]) == data
    assert host.pending == {}  # nothing kept after the capture


def test_a_capture_whose_chunks_were_lost_is_busy_so_the_extension_resends():
    rec = Recorder()
    host = nh.Host(rec)
    msgs, header = chunks_of("big", os.urandom(nh.CHUNK_BYTES + 5))
    host.handle(msgs[0])  # the second chunk never arrived (host restarted in between)
    ack = host.handle(capture("big", image=header))
    assert ack["status"] == "busy" and ack["retry_after"] == nh.LOST_CHUNKS_RETRY and not rec.sent


def test_chunks_that_dont_match_the_sha256_are_rejected():
    host = nh.Host(Recorder())
    msgs, header = chunks_of("big", os.urandom(nh.CHUNK_BYTES + 5))
    for m in msgs:
        host.handle(m)
    ack = host.handle(capture("big", image={**header, "sha256": "0" * 64}))
    assert ack["status"] == "rejected"


def test_malformed_chunks_are_dropped_and_their_capture_fails():
    host = nh.Host(Recorder(), max_image=nh.CHUNK_BYTES * 2)
    for bad in [{"type": "chunk", "id": "x", "index": 5, "count": 2, "data": "AAAA"},
                {"type": "chunk", "id": "x", "index": 0, "count": 999, "data": "AAAA"},  # over the image cap
                {"type": "chunk", "id": "x", "index": 0, "count": 1, "data": "A" * (nh.CHUNK_B64 + 4)},
                {"type": "chunk", "id": "../x", "index": 0, "count": 1, "data": "AAAA"}]:
        assert host.handle(bad) is None
    assert host.pending == {}
    assert host.handle(capture("x", image={"chunks": 3, "size": 10, "sha256": "a" * 64}))["status"] == "rejected"


def test_only_a_few_unfinished_captures_are_kept_in_memory():
    host = nh.Host(Recorder())
    for n in range(nh.MAX_PENDING + 3):
        host.handle({"type": "chunk", "id": f"c{n}", "index": 0, "count": 2, "data": "AAAA"})
    assert list(host.pending) == [f"c{n}" for n in range(3, nh.MAX_PENDING + 3)]


def test_unknown_messages_are_rejected_and_a_failing_forward_is_busy():
    def boom(_):
        raise RuntimeError("disk on fire")

    assert nh.Host(Recorder()).handle({"type": "nope", "id": "q"})["status"] == "rejected"
    assert nh.Host(boom).handle(capture())["status"] == "busy"


# ---------- forwarding to the app ----------

def write_info(home: Path, port=4321, token="tok"):
    home.mkdir(parents=True, exist_ok=True)
    (home / nh.APP_FILE).write_text(json.dumps({"port": port, "token": token, "pid": 1, "version": "0.1.0"}))


def test_no_app_json_means_the_app_is_not_running(tmp_path):
    ack = nh.forward_to_app(capture(), home=tmp_path)
    assert ack == {"type": "ack", "id": "c1", "status": "busy", "error": "app_not_running", "retry_after": 30}


def test_forward_posts_with_the_token_and_returns_the_apps_ack(tmp_path):
    write_info(tmp_path)
    seen = {}

    def handler(request: httpx.Request):
        seen["url"], seen["token"] = str(request.url), request.headers["x-justcreate-sync"]
        return httpx.Response(200, json={"type": "ack", "id": "c1", "status": "duplicate", "image_id": "i9"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        ack = nh.forward_to_app(capture(), home=tmp_path, client=client)
    assert seen == {"url": "http://127.0.0.1:4321/sync", "token": "tok"}
    assert ack["status"] == "duplicate" and ack["image_id"] == "i9"


@pytest.mark.parametrize("response", [httpx.Response(403), httpx.Response(200, text="not json"),
                                      httpx.ConnectError("refused")])
def test_an_app_that_is_gone_or_stale_means_busy(tmp_path, response):
    write_info(tmp_path)

    def handler(request):
        if isinstance(response, Exception):
            raise response
        return response

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        ack = nh.forward_to_app(capture(), home=tmp_path, client=client)
    assert ack["status"] == "busy" and ack["id"] == "c1"


# ---------- origin ----------

def test_only_our_extension_may_start_the_host():
    assert nh.caller_origin([ORIGIN, "--parent-window=0"]) == ORIGIN
    assert nh.origin_allowed(ORIGIN, [EXT])
    assert not nh.origin_allowed("chrome-extension://" + "b" * 32 + "/", [EXT])
    assert not nh.origin_allowed(None, [EXT])
    out = io.BytesIO()
    assert nh.run(["chrome-extension://" + "b" * 32 + "/"], io.BytesIO(frame({"type": "hello"})), out,
                  extension_ids=[EXT]) == 1
    assert out.getvalue() == b""


def test_run_answers_until_the_browser_closes_the_pipe():
    rec = Recorder()
    stdin = io.BytesIO(frame({"type": "hello", "protocol": 1}) + frame(capture()))
    out = io.BytesIO()
    assert nh.run([ORIGIN], stdin, out, host=nh.Host(rec, app_running=lambda: True), extension_ids=[EXT]) == 0
    hello, ack = unframe(out.getvalue())
    assert hello["type"] == "hello" and ack["status"] == "saved"


# ---------- a real host process against a real app server ----------

@pytest.fixture
def app_server(tmp_path, monkeypatch):
    """The desktop app's HTTP side on a free port, app.json written like desktop.main does."""
    import dataclasses

    import uvicorn

    from worker import desktop
    from worker.config import load_settings

    home = tmp_path / "home"
    monkeypatch.setenv("JUSTCREATE_HOME", str(home))
    settings = dataclasses.replace(load_settings(require_supabase=False), local_home=str(home), local_store=True,
                                   job_store="sqlite", job_db_path=str(home / "jobs.db"))
    app = desktop.create_app(settings, "secret-token", home)
    sock = desktop.bind(0)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    desktop.write_app_info(home, {"port": port, "token": "secret-token", "pid": os.getpid(), "version": APP_VERSION})
    yield home, port, app
    server.should_exit = True
    thread.join(5)
    app.state.store.close()


def talk(home: Path, messages: list[dict], origin=ORIGIN) -> tuple[int, list[dict]]:
    env = {**os.environ, "JUSTCREATE_HOME": str(home), "JUSTCREATE_EXTENSION_IDS": EXT,
           "PYTHONPATH": str(WORKER_DIR)}
    proc = subprocess.run([sys.executable, "-m", "worker.native_host", origin, "--parent-window=0"],
                          input=b"".join(frame(m) for m in messages), capture_output=True, env=env, timeout=60)
    return proc.returncode, unframe(proc.stdout)


def test_host_process_delivers_chunked_and_duplicate_captures_to_the_app(app_server):
    home, port, app = app_server
    data = png_bytes((900, 700))  # incompressible enough? pad to force chunks either way
    data += os.urandom(nh.CHUNK_BYTES * 2)  # PNG readers ignore bytes after IEND
    msgs, header = chunks_of("cap-1", data)
    code, replies = talk(home, [{"type": "hello", "protocol": 1, "extension_version": "0.1.0"}, *msgs,
                                capture("cap-1", image=header, alt_text="blue"),
                                capture("cap-2", image={"data": base64.b64encode(data).decode()})])
    assert code == 0
    hello, first, second = replies
    assert hello["app_running"] is True and hello["app_version"] == APP_VERSION
    assert first["status"] == "saved" and first["id"] == "cap-1"
    assert second == {**second, "status": "duplicate", "id": "cap-2", "image_id": first["image_id"]}
    stored = app.state.store.image_by_hash(hashlib.sha256(data).hexdigest())
    assert stored and (home / stored["path"]).read_bytes() == data


def test_host_process_says_busy_when_the_app_is_closed(tmp_path):
    code, replies = talk(tmp_path / "nohome", [{"type": "hello", "protocol": 1}, capture("c9")])
    assert code == 0
    assert replies[0]["app_running"] is False
    assert replies[1]["status"] == "busy" and replies[1]["error"] == "app_not_running"


def test_host_process_refuses_another_extension(tmp_path):
    code, replies = talk(tmp_path, [{"type": "hello", "protocol": 1}], origin="chrome-extension://" + "c" * 32 + "/")
    assert code == 1 and replies == []


def test_sync_refuses_a_request_without_this_runs_token(app_server):
    _, port, _ = app_server
    body = json.dumps(capture()).encode()
    for token in ("1", "wrong", None):
        headers = {"x-justcreate-sync": token} if token else {}
        assert httpx.post(f"http://127.0.0.1:{port}/sync", content=body, headers=headers,
                          trust_env=False).status_code == 403


# ---------- tools (Colors / Find font from the extension) ----------

def tool_message(**extra):
    return {"type": "tool", "id": "t1", "tool": "color", "image": {"data": "aGk="}, **extra}


def test_a_tool_request_is_forwarded_and_its_result_returned():
    seen = []
    host = nh.Host(Recorder(), tool=lambda m: seen.append(m) or {"type": "tool_result", "id": m["id"], "result": {"ok": 1}})
    assert host.handle(tool_message(region=[0, 0, 10, 10])) == {"type": "tool_result", "id": "t1", "result": {"ok": 1}}
    assert seen[0]["region"] == [0, 0, 10, 10]


def test_a_tool_image_can_come_in_chunks():
    data = bytes(range(256)) * 3000
    seen = []
    host = nh.Host(Recorder(), tool=lambda m: seen.append(m) or {"type": "tool_result", "id": "t1", "result": {}})
    b64 = base64.b64encode(data).decode()
    step = nh.CHUNK_B64
    parts = [b64[i:i + step] for i in range(0, len(b64), step)]
    for i, part in enumerate(parts):
        assert host.handle({"type": "chunk", "id": "t1", "index": i, "count": len(parts), "data": part}) is None
    header = {"chunks": len(parts), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert host.handle(tool_message(image=header))["result"] == {}
    assert base64.b64decode(seen[0]["image"]["data"]) == data


def test_bad_tool_requests_get_an_error_not_a_crash():
    host = nh.Host(Recorder(), tool=lambda m: 1 / 0)
    assert host.handle(tool_message(tool="rm"))["error"] == "unknown tool"
    assert "bytes" in host.handle(tool_message(image={"url": "https://x"}))["error"]
    assert host.handle(tool_message())["type"] == "tool_result" and "error" in host.handle(tool_message())


def test_forward_tool_posts_to_the_tool_route(tmp_path):
    write_info(tmp_path)
    seen = {}

    def handler(request: httpx.Request):
        seen["url"], seen["token"] = str(request.url), request.headers["x-justcreate-sync"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"tool": "font", "lines": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        out = nh.forward_tool(tool_message(tool="font", region=[1, 2, 3, 4]), home=tmp_path, client=client)
    assert seen["url"] == "http://127.0.0.1:4321/tools/font" and seen["token"] == "tok"
    assert seen["body"] == {"image": "aGk=", "region": [1, 2, 3, 4]}
    assert out == {"type": "tool_result", "id": "t1", "result": {"tool": "font", "lines": []}}


def test_forward_tool_explains_what_went_wrong(tmp_path):
    assert "isn't running" in nh.forward_tool(tool_message(), home=tmp_path)["error"]
    write_info(tmp_path)
    for response, words in ((httpx.Response(404), "Update"), (httpx.Response(400, json={"error": "not an image"}), "not an image")):
        with httpx.Client(transport=httpx.MockTransport(lambda r, resp=response: resp)) as client:
            assert words in nh.forward_tool(tool_message(), home=tmp_path, client=client)["error"]


# ---------- start the app (Part 4 §23.7) ----------

def test_start_app_message_replies_with_the_outcome():
    host = nh.Host(Recorder(), app_running=lambda: False, starter=lambda: (True, None))
    assert host.handle({"type": "start_app", "id": "s1"}) == {"type": "start_app_result", "id": "s1", "ok": True}
    host = nh.Host(Recorder(), app_running=lambda: False, starter=lambda: (False, "nope"))
    assert host.handle({"type": "start_app", "id": "s2"}) == {"type": "start_app_result", "id": "s2", "ok": False,
                                                                "error": "nope"}


def test_start_app_does_nothing_when_the_app_answers():
    ran = []
    assert nh.start_app(answering=lambda: True, command=lambda: ["x"], run=ran.append) == (True, None)
    assert ran == []


def test_start_app_launches_and_waits_until_it_answers():
    ran, calls = [], iter([False, False, False, True])
    ok, error = nh.start_app(answering=lambda: next(calls), command=lambda: ["app", "--background"],
                             run=ran.append, sleep=lambda s: None)
    assert (ok, error) == (True, None) and ran == [["app", "--background"]]


def test_start_app_reports_not_installed_and_never_answering():
    assert nh.start_app(answering=lambda: False, command=lambda: None, run=lambda c: None)[0] is False
    ok, error = nh.start_app(answering=lambda: False, command=lambda: ["app"], run=lambda c: None,
                             wait=0.01, sleep=lambda s: None)
    assert ok is False and "isn't answering" in error

    def boom(cmd):
        raise OSError("denied")
    assert nh.start_app(answering=lambda: False, command=lambda: ["app"], run=boom)[1] == \
        "The JustCreate app couldn't be started."


def test_app_running_needs_health_not_just_app_json(tmp_path):
    (tmp_path / nh.APP_FILE).write_text(json.dumps({"port": 9, "token": "t", "pid": 1}), "utf-8")
    assert nh.read_app_info(tmp_path) is not None
    assert nh.app_answering(tmp_path, timeout=0.5) is False  # a crashed app left app.json behind


def test_app_answering_true_for_the_running_app(app_server):
    home, _port, _app = app_server
    assert nh.app_answering(home) is True


def test_dev_app_command_runs_this_checkout():
    cmd = nh.app_command()
    assert cmd[1:] == ["-m", "worker", "app", "--background"]


def test_status_message_rechecks_the_app():
    up = [False]
    host = nh.Host(Recorder(), app_running=lambda: up[0])
    assert host.handle({"type": "status", "id": "q1"}) == {"type": "status_result", "id": "q1", "app_running": False}
    up[0] = True
    assert host.handle({"type": "status", "id": "q2"})["app_running"] is True
