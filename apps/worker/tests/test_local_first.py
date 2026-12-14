"""Part 4 (local-first app) pieces: the board's live event stream, waiting for the network, the
gateway's daily limit as an endpoint state, background work paused for user jobs, warming the
endpoint on a capture batch, and image-URL fetches pinned to the address that was checked."""

import base64
import dataclasses
import io
import json
import os
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from PIL import Image

from worker import config, jobs, llm, network, sync
from worker.queue import PRIORITY_BACKGROUND, PRIORITY_NORMAL, PRIORITY_USER, SqliteQueue

from test_llm import BASE


def png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 40, 40)).save(buf, "PNG")
    return buf.getvalue()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    network.forget()
    saved = dict(llm._status)
    yield
    network.forget()
    llm._status.clear()
    llm._status.update(saved)


# ---------- network ----------

def test_online_with_no_provider_is_true():
    settings = dataclasses.replace(BASE, llm_provider=None, hf_base_url=None)
    assert network.online(settings, "spec") is True


def test_online_probes_the_first_provider_host_and_caches(monkeypatch):
    port = free_port()  # nothing listens: refused
    monkeypatch.setenv("GROQ_BASE_URL", f"http://127.0.0.1:{port}")
    settings = dataclasses.replace(BASE, groq_api_key="gsk_x", llm_provider="groq")
    assert network.endpoint(settings, "groq") == ("127.0.0.1", port)
    assert network.online(settings, "spec") is False

    listener = socket.socket()
    listener.bind(("127.0.0.1", port))
    listener.listen(1)
    try:
        assert network.online(settings, "spec") is False  # cached for CACHE_SECONDS
        network.forget()
        assert network.online(settings, "spec") is True
    finally:
        listener.close()


def test_endpoint_defaults_and_hf():
    settings = dataclasses.replace(BASE, hf_base_url="https://gw.example.com/v1")
    assert network.endpoint(settings, "hf") == ("gw.example.com", 443)
    assert network.endpoint(settings, "anthropic") == ("api.anthropic.com", 443)
    assert network.endpoint(settings, "nope") is None


class FakeQueue:
    def __init__(self):
        self.finished = []

    def finish(self, job, values):
        self.finished.append(values)

    def touch(self, job):
        pass


def test_desktop_spec_job_waits_for_the_network(monkeypatch):
    monkeypatch.setattr(network, "online", lambda settings, task: False)
    events = []
    queue = FakeQueue()
    worker = jobs.Worker(dataclasses.replace(BASE, local_store=True), db=None, queue=queue, on_event=events.append)
    ran = []
    monkeypatch.setattr(jobs, "run_spec_job", lambda *a, **k: ran.append(1))
    job = {"id": "j1", "kind": "spec", "user_id": "u", "board_id": "b1", "reference_id": None, "attempts": 1, "params": {}}
    worker._run_once(job)
    assert ran == []
    values = queue.finished[-1]
    assert values["status"] == "pending" and values["error"] == network.WAITING and values["attempts"] == 0
    assert datetime.fromisoformat(values["run_after"]) > datetime.now(timezone.utc) + timedelta(seconds=30)
    assert events == [{"type": "job.finished", "kind": "spec", "status": "pending", "board_id": "b1", "reference_id": None}]


def test_online_worker_never_waits(monkeypatch):
    """The online worker (Supabase, Modal) keeps its behaviour: no probe, no wait."""
    monkeypatch.setattr(network, "online", lambda settings, task: pytest.fail("probed"))
    worker = jobs.Worker(dataclasses.replace(BASE, local_store=False), db=None, queue=FakeQueue())
    worker._need_network("spec")


def test_finished_job_is_announced(monkeypatch):
    events = []
    queue = FakeQueue()
    worker = jobs.Worker(dataclasses.replace(BASE, local_store=True), db=None, queue=queue, on_event=events.append)
    monkeypatch.setattr(worker, "cluster", lambda user, board: None)
    worker._run_once({"id": "j2", "kind": "cluster", "user_id": "u", "board_id": "b2", "attempts": 1})
    assert queue.finished[-1]["status"] == "done"
    assert events[-1]["status"] == "done" and events[-1]["board_id"] == "b2"


# ---------- daily limit ----------

def test_daily_budget_429_marks_the_endpoint_limited():
    body = json.dumps({"error": {"message": "Daily budget used up", "code": "daily_budget_exceeded"}})
    llm._hf_failed(llm.HFError(429, body, "3600"))
    status = llm.endpoint_status()
    assert status["state"] == "limited"
    assert 3500 < status["resets_at"] - time.time() <= 3600
    llm._hf_failed(llm.HFError(429, "slow down", "5"))  # an ordinary rate limit is not "limited"
    assert llm.endpoint_status()["state"] == "down" and "resets_at" not in llm.endpoint_status()
    llm._hf_failed(llm.HFError(503, "loading"))
    assert llm.endpoint_status()["state"] == "warming"


# ---------- pre-emption ----------

def test_background_work_waits_while_a_user_job_runs(tmp_path):
    settings = dataclasses.replace(BASE, job_store="sqlite")
    q = SqliteQueue(tmp_path / "jobs.db", settings)
    try:
        q.enqueue("u", "cluster", board_id="bg", priority=PRIORITY_BACKGROUND)
        q.enqueue("u", "analyze", reference_id="cap", priority=PRIORITY_NORMAL)
        q.enqueue("u", "spec", board_id="mine", priority=PRIORITY_USER)
        first = q.claim()
        assert first["kind"] == "spec"  # the user's job first
        second = q.claim()
        assert second["kind"] == "analyze"  # captures still run beside it
        assert q.claim() is None  # the background re-cluster waits for the user's job
        q.finish(first, {"status": "done"})
        assert q.claim()["kind"] == "cluster"
    finally:
        q.close()


# ---------- warm-up on a capture batch ----------

def test_capture_batch_warms_a_sleeping_endpoint_once(tmp_path, monkeypatch):
    from worker import desktop
    from worker.store import LocalStore

    calls = []
    monkeypatch.setattr(llm, "warm_up", lambda settings: calls.append(1) or True)
    settings = dataclasses.replace(BASE, local_home=str(tmp_path), llm_provider="hf", hf_base_url="https://gw.example.com/v1",
                                   hf_api_key="jcg_x", hf_model="m", job_store="sqlite")
    store = LocalStore(tmp_path)
    q = SqliteQueue(tmp_path / "jobs.db", settings)
    try:
        pipe = desktop.Pipeline(settings, store, q)
        llm._set_status("down", "asleep")
        t = [1000.0]
        assert pipe.warm(clock=lambda: t[0]) is True
        assert pipe.warm(clock=lambda: t[0] + 10) is False  # one per REWARM_SECONDS
        t[0] += desktop.REWARM_SECONDS + 1
        llm._set_status("up")
        assert pipe.warm(clock=lambda: t[0]) is False  # already up
        llm._set_status("limited")
        assert pipe.warm(clock=lambda: t[0]) is False  # no budget: don't ping
        for _ in range(50):
            if calls:
                break
            time.sleep(0.02)
        assert calls == [1]
    finally:
        q.close()
        store.close()


# ---------- live board events ----------

@pytest.fixture
def live_app(tmp_path, monkeypatch):
    import uvicorn

    from worker import desktop

    monkeypatch.setattr(config, "ROOT", tmp_path / "no-repo")
    for name in ("LLM_PROVIDER", "HF_BASE_URL", "HF_MODEL", "HF_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY",
                 "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JUSTCREATE_HOME", str(tmp_path))
    settings = dataclasses.replace(config.load_settings(require_supabase=False), local_home=str(tmp_path),
                                   local_store=True, job_store="sqlite", job_db_path=str(tmp_path / "jobs.db"),
                                   measure_fonts=False, embeddings="off", llm_cache_path=None)
    app = desktop.create_app(settings, "tok", tmp_path, pipeline=False)
    sock = desktop.bind(0)
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    base = f"http://127.0.0.1:{port}"
    with httpx.Client(base_url=base, trust_env=False, timeout=10) as client:
        path = client.post("/ui/session", headers={"X-JustCreate-Sync": "tok"}).json()["path"]
        client.get(path)
        yield app, client, base
    server.should_exit = True
    thread.join(5)
    app.state.store.close()


def test_board_events_stream_a_new_capture_within_a_second(live_app):
    app, client, base = live_app
    assert client.get("/ui/api/events", cookies={"jc_ui": "nope"}).status_code == 401
    got: list[str] = []

    def read():
        with client.stream("GET", "/ui/api/events") as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            for line in response.iter_lines():
                got.append(line)
                if line.startswith("data:"):
                    return

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    time.sleep(0.3)  # subscribed
    started = time.monotonic()
    ack = client.post("/sync", headers={"X-JustCreate-Sync": "tok", "content-type": "application/json"},
                      content=json.dumps({"type": "capture", "id": "c1", "image": {"data": base64.b64encode(png()).decode()},
                                          "page_url": "https://example.com/", "captured_at": "2026-12-13T10:00:00Z"}))
    assert ack.json()["status"] == "saved"
    reader.join(5)
    assert time.monotonic() - started < 1.0
    data = json.loads(next(line for line in got if line.startswith("data:"))[5:])
    assert data["type"] == "image.saved" and data["image_id"] == ack.json()["image_id"]
    assert "path" not in json.dumps(data) and "page_url" not in data  # ids only


def test_board_events_refuse_a_foreign_origin(live_app):
    _app, client, _base = live_app
    response = client.get("/ui/api/events", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


# ---------- DNS rebinding ----------

def test_pinned_backend_connects_to_the_checked_address(monkeypatch):
    answers = iter([[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]])
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: next(answers))
    seen = []
    monkeypatch.setattr(sync.httpcore.SyncBackend, "connect_tcp",
                        lambda self, host, port, **kw: seen.append((host, port)) or "stream")
    assert sync._PinnedBackend().connect_tcp("cdn.example.com", 443) == "stream"
    assert seen == [("93.184.216.34", 443)]  # the address, not a second lookup of the name


def test_pinned_backend_refuses_a_name_that_now_points_home(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(sync.Rejected):
        sync._PinnedBackend().connect_tcp("rebind.example.com", 443)


def test_fetch_public_uses_the_pinned_transport_by_default():
    transport = sync._pinned_transport()
    assert isinstance(transport._pool._network_backend, sync._PinnedBackend)
    transport.close()
