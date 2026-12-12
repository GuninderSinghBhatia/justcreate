"""Phase 5: local storage (SQLite + library files, migrations, export) and the sync service
(validation, dedupe, acks, events, backpressure, URL fetches, the loopback HTTP routes)."""

import base64
import hashlib
import io
import json
import socket
import sqlite3
import threading
import zipfile
from dataclasses import replace

import httpx
import pytest
from PIL import Image

from worker import store as store_mod
from worker.queue import PRIORITY_USER, SqliteQueue
from worker.store import LocalStore, NotFound
from worker.sync import Events, Rejected, SyncService, fetch_public, mount, sniff

from test_llm import BASE

S = replace(BASE, sync_max_image_bytes=200_000, queue_max_pending=1)


def png(color=(200, 30, 30), size=(8, 6)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def msg(data: bytes | None = None, item="item-1", **extra) -> dict:
    return {"type": "capture", "id": item, "image": {"data": base64.b64encode(data or png()).decode()},
            "page_url": "https://example.com/page", "page_title": "Example", "captured_at": "2026-12-11T10:00:00Z", **extra}


@pytest.fixture
def store(tmp_path):
    s = LocalStore(tmp_path / "home")
    yield s
    s.close()


@pytest.fixture
def sync(store):
    return SyncService(store, S)


# ---------- storage ----------

def test_fresh_store_has_every_table_at_the_latest_version(store):
    tables = {r[0] for r in store._db.execute("select name from sqlite_master where type='table'")}
    assert {"boards", "images", "clusters", "cluster_images", "usage"} <= tables
    assert store.version == store_mod.SCHEMA_VERSION


def test_migrations_upgrade_an_older_file_in_place(tmp_path, monkeypatch):
    s = LocalStore(tmp_path / "h")
    board = s.create_board("Kept")
    s.close()
    monkeypatch.setattr(store_mod, "MIGRATIONS", [*store_mod.MIGRATIONS, "alter table boards add column color text"])
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", len(store_mod.MIGRATIONS))
    s = LocalStore(tmp_path / "h")
    assert s.version == len(store_mod.MIGRATIONS)
    assert s.board(board["id"])["name"] == "Kept" and "color" in s.board(board["id"])
    s.close()


def test_a_failing_migration_changes_nothing(tmp_path, monkeypatch):
    LocalStore(tmp_path / "h").close()
    monkeypatch.setattr(store_mod, "MIGRATIONS", [*store_mod.MIGRATIONS, "create table extra (x int); select * from nope"])
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", len(store_mod.MIGRATIONS))
    with pytest.raises(sqlite3.OperationalError):
        LocalStore(tmp_path / "h")
    db = sqlite3.connect(tmp_path / "h" / "justcreate.db")
    assert db.execute("pragma user_version").fetchone()[0] == len(store_mod.MIGRATIONS) - 1
    assert not db.execute("select 1 from sqlite_master where name='extra'").fetchone()
    db.close()


def test_a_file_from_a_newer_app_is_refused(tmp_path):
    LocalStore(tmp_path / "h").close()
    db = sqlite3.connect(tmp_path / "h" / "justcreate.db")
    db.execute("pragma user_version=99")
    db.close()
    with pytest.raises(RuntimeError, match="v99"):
        LocalStore(tmp_path / "h")


def test_images_are_files_in_the_library_and_paths_in_the_db(store):
    data = png()
    sha = hashlib.sha256(data).hexdigest()
    image, created = store.add_image(data, sha, "png", "image/png", page_title="t")
    assert created and image["path"] == f"library/{sha}.png"
    assert (store.home / image["path"]).read_bytes() == data
    assert image["board_id"] == store.inbox()["id"]
    again, created = store.add_image(data, sha, "png", "image/png")
    assert not created and again["id"] == image["id"]
    assert not list(store.library.glob(".incoming-*"))


def test_inbox_is_created_once(store):
    assert store.inbox()["id"] == store.inbox()["id"]
    assert [b["name"] for b in store.boards()] == ["Inbox"]


def test_moving_an_image_leaves_the_old_boards_clusters(store):
    a, b = store.create_board("A"), store.create_board("B")
    img, _ = store.add_image(png(), "h1", "png", "image/png", board_id=a["id"])
    store.replace_suggested_clusters(a["id"], [{"name": "Red", "image_ids": [img["id"]]}])
    store.move_image(img["id"], b["id"])
    assert store.image(img["id"])["board_id"] == b["id"]
    assert store.clusters(a["id"])[0]["image_ids"] == []
    with pytest.raises(NotFound):
        store.move_image("nope", b["id"])


def test_suggested_clusters_are_replaced_and_others_kept(store):
    board = store.create_board("A")
    other = store.create_board("B")
    mine, _ = store.add_image(png((1, 2, 3)), "h1", "png", "image/png", board_id=board["id"])
    theirs, _ = store.add_image(png((4, 5, 6)), "h2", "png", "image/png", board_id=other["id"])
    store.replace_suggested_clusters(board["id"], [{"name": "Old", "image_ids": [mine["id"]]}])
    store._db.execute("insert into clusters (id, board_id, name, source, status, created_at) values ('u', ?, 'Mine', 'user', 'accepted', 'x')",
                      (board["id"],))
    store.replace_suggested_clusters(board["id"], [{"name": "New", "image_ids": [mine["id"], theirs["id"], mine["id"]]}])
    clusters = {c["name"]: c for c in store.clusters(board["id"])}
    assert set(clusters) == {"Mine", "New"}
    assert clusters["New"]["image_ids"] == [mine["id"]]


def test_usage_adds_up_per_day_provider_model_task(store):
    store.record_usage("hf", "m", "spec", 100, 50, day="2026-12-11")
    store.record_usage("hf", "m", "spec", 10, 5, day="2026-12-11")
    store.record_usage("groq", "g", "analysis", 1, 1, day="2026-12-12")
    rows = store.usage()
    assert rows[0] == {"day": "2026-12-11", "provider": "hf", "model": "m", "task": "spec",
                       "requests": 2, "input_tokens": 110, "output_tokens": 55}
    assert len(store.usage(since="2026-12-12")) == 1


def test_export_as_a_folder_and_as_a_zip(store, tmp_path):
    board = store.create_board("Mood")
    a, _ = store.add_image(png((1, 1, 1)), "ha", "png", "image/png", board_id=board["id"], page_url="https://a.test")
    b, _ = store.add_image(png((9, 9, 9)), "hb", "png", "image/png", board_id=board["id"])
    store.replace_suggested_clusters(board["id"], [{"name": "Dark", "image_ids": [a["id"]]}])

    folder = store.export_board(board["id"], tmp_path / "out")
    manifest = json.loads((folder / "board.json").read_text(encoding="utf-8"))
    assert manifest["board"]["name"] == "Mood"
    assert [i["id"] for i in manifest["images"]] == [a["id"], b["id"]]
    assert manifest["clusters"][0]["image_ids"] == [a["id"]]
    assert (folder / manifest["images"][0]["file"]).read_bytes() == store.file_path(a).read_bytes()
    with pytest.raises(FileExistsError):
        store.export_board(board["id"], tmp_path / "out")

    path = store.export_board(board["id"], tmp_path / "mood.zip")
    with zipfile.ZipFile(path) as z:
        assert set(z.namelist()) == {"board.json", "images/ha.png", "images/hb.png"}
        assert z.read("images/hb.png") == store.file_path(b).read_bytes()
    assert store.export_board(board["id"], tmp_path / "plain", as_zip=True).name == "plain.zip"


# ---------- sync: acks, dedupe, events ----------

def test_a_capture_is_stored_acked_and_announced(sync, store):
    events = sync.events.subscribe()
    ack = sync.handle(msg(alt_text="a\nred\x00 square"))
    assert ack["type"] == "ack" and ack["id"] == "item-1" and ack["status"] == "saved"
    image = store.image(ack["image_id"])
    assert image["page_url"] == "https://example.com/page" and image["alt_text"] == "a red square"
    assert (image["width"], image["height"]) == (8, 6) and image["mime"] == "image/png"
    assert image["captured_at"].startswith("2026-12-11T10:00:00")
    event = events.get_nowait()
    assert event["type"] == "image.saved" and event["image"]["id"] == ack["image_id"]


def test_a_resent_capture_is_a_duplicate_with_the_same_id(sync):
    first = sync.handle(msg())
    events = sync.events.subscribe()
    again = sync.handle(json.dumps(msg(item="item-2")))
    assert again["status"] == "duplicate" and again["image_id"] == first["image_id"] and again["id"] == "item-2"
    assert events.empty()


def test_the_same_image_twice_at_once_makes_one_row(sync, store):
    acks = []
    threads = [threading.Thread(target=lambda i=i: acks.append(sync.handle(msg(item=f"i{i}")))) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({a["image_id"] for a in acks}) == 1
    assert sorted(a["status"] for a in acks) == ["duplicate"] * 5 + ["saved"]
    assert len(store.images(store.inbox()["id"])) == 1


def test_capture_to_a_named_board(sync, store):
    board = store.create_board("Refs")
    ack = sync.handle(msg(board_id=board["id"]))
    assert store.image(ack["image_id"])["board_id"] == board["id"]


@pytest.mark.parametrize("message, error", [
    ("not json", "not JSON"),
    ([1, 2], "JSON object"),
    ({"type": "hello", "id": "x"}, "unknown message type"),
    ({**msg(), "id": ""}, "id"),
    ({**msg(), "image": {"data": "!!!"}}, "base64"),
    ({**msg(), "image": {"data": "aGk=", "url": "https://x.test/a.png"}}, "exactly one"),
    ({**msg(), "image": {"url": "file:///etc/passwd"}}, "http"),
    ({**msg(), "page_url": "javascript:alert(1)"}, "page_url"),
    ({**msg(), "board_id": "missing"}, "no board"),
    (msg(b"<svg xmlns='http://www.w3.org/2000/svg'/>"), "not a JPEG"),
    (msg(b"<html><script>x</script></html>"), "not a JPEG"),
    ({**msg(), "image": {"data": ""}}, "exactly one"),
])
def test_bad_messages_are_rejected_not_stored(sync, store, message, error):
    ack = sync.handle(message)
    assert ack["status"] == "rejected" and error in ack["error"]
    assert store.boards() == [] or all(b["image_count"] == 0 for b in store.boards())


def test_size_limits(sync):
    big = b"\x89PNG\r\n\x1a\n" + b"\0" * (S.sync_max_image_bytes + 1)
    assert "larger than" in sync.handle(msg(big))["error"]
    assert sync.handle("x" * (sync.max_message + 1))["error"] == "message is too large"


def test_backpressure_answers_busy_and_stores_nothing(store, tmp_path):
    q = SqliteQueue(tmp_path / "jobs.db", S)
    try:
        sync = SyncService(store, S, queue=q)
        assert sync.handle(msg())["status"] == "saved"
        q.enqueue("u", "analyze", reference_id="r1")  # QUEUE_MAX_PENDING=1 → full
        ack = sync.handle(msg(png((0, 0, 255)), item="later"))
        assert ack["status"] == "busy" and ack["retry_after"] > 0 and ack["id"] == "later"
        assert len(store.images(store.inbox()["id"])) == 1
        assert q.accepting(PRIORITY_USER)
    finally:
        q.close()


def test_a_store_failure_is_busy_so_the_extension_keeps_the_item(sync, monkeypatch):
    monkeypatch.setattr(sync.store, "add_image", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert sync.handle(msg())["status"] == "busy"


# ---------- sync: images by URL ----------

def test_capture_by_url_fetches_the_bytes(store):
    seen = []
    sync = SyncService(store, S, fetch=lambda url, cap: seen.append((url, cap)) or png())
    ack = sync.handle({**msg(), "image": {"url": "https://cdn.test/a.png"}})
    assert ack["status"] == "saved" and seen == [("https://cdn.test/a.png", S.sync_max_image_bytes)]
    assert store.image(ack["image_id"])["source_url"] == "https://cdn.test/a.png"


def test_an_unreachable_image_site_is_busy_a_refused_one_rejected(store):
    def down(url, cap):
        raise httpx.ConnectError("down")

    def private(url, cap):
        raise Rejected("image URL points at a local or private address")

    assert SyncService(store, S, fetch=down).handle({**msg(), "image": {"url": "https://x.test/a"}})["status"] == "busy"
    assert SyncService(store, S, fetch=private).handle({**msg(), "image": {"url": "https://x.test/a"}})["status"] == "rejected"


@pytest.fixture
def dns(monkeypatch):
    table = {"cdn.test": "93.184.216.34", "internal.test": "10.0.0.5", "loop.test": "127.0.0.1", "v6.test": "::1"}

    def resolve(host, port, *a, **k):
        if host not in table:
            raise socket.gaierror("unknown")
        family = socket.AF_INET6 if ":" in table[host] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (table[host], port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def test_fetch_refuses_private_addresses_even_after_a_redirect(dns):
    body = png()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/hop":
            return httpx.Response(302, headers={"location": "http://internal.test/secret.png"})
        return httpx.Response(200, content=body)

    transport = httpx.MockTransport(handler)
    assert fetch_public("https://cdn.test/a.png", 10_000, transport) == body
    for url in ("http://internal.test/a", "http://loop.test/a", "http://v6.test/a", "https://cdn.test/hop"):
        with pytest.raises(Rejected, match="private"):
            fetch_public(url, 10_000, transport)
    with pytest.raises(Rejected, match="resolve"):
        fetch_public("https://nowhere.test/a", 10_000, transport)


def test_fetch_caps_size_and_sorts_errors(dns):
    def handler(request: httpx.Request) -> httpx.Response:
        return {"/big": httpx.Response(200, content=b"x" * 5000),
                "/gone": httpx.Response(404), "/down": httpx.Response(503),
                "/loop": httpx.Response(302, headers={"location": "/loop"})}[request.url.path]

    transport = httpx.MockTransport(handler)
    with pytest.raises(Rejected, match="larger"):
        fetch_public("https://cdn.test/big", 1000, transport)
    with pytest.raises(Rejected, match="404"):
        fetch_public("https://cdn.test/gone", 1000, transport)
    with pytest.raises(ConnectionError, match="503"):
        fetch_public("https://cdn.test/down", 1000, transport)
    with pytest.raises(Rejected, match="redirects"):
        fetch_public("https://cdn.test/loop", 1000, transport)


def test_sniff_reads_types_from_bytes():
    assert sniff(png()) == ("png", "image/png")
    assert sniff(b"\xff\xd8\xff\xe0rest") == ("jpg", "image/jpeg")
    assert sniff(b"GIF89a...") == ("gif", "image/gif")
    assert sniff(b"RIFF\0\0\0\0WEBPVP8 ") == ("webp", "image/webp")
    assert sniff(b"\0\0\0\x1cftypavif\0\0\0\0avifmif1") == ("avif", "image/avif")
    assert sniff(b"\0\0\0\x18ftypmp42\0\0\0\0isom") is None  # a video
    assert sniff(b"<?xml") is None


# ---------- events + HTTP ----------

def test_a_slow_listener_loses_events_instead_of_blocking():
    events = Events(backlog=2)
    q = events.subscribe()
    for n in range(5):
        events.publish({"type": "image.saved", "n": n})
    assert [q.get_nowait()["n"] for _ in range(2)] == [0, 1]
    events.unsubscribe(q)
    events.publish({"type": "x"})
    assert q.empty()


@pytest.fixture
def client(sync):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    mount(app, sync, keepalive=0.05)
    return TestClient(app, base_url="http://127.0.0.1:8100")


def test_sync_route_takes_local_requests_with_the_header_only(client):
    body = json.dumps(msg())
    assert client.post("/sync", content=body).status_code == 403
    assert client.post("/sync", content=body, headers={"x-justcreate-sync": "1", "host": "evil.test"}).status_code == 403
    ok = client.post("/sync", content=body, headers={"x-justcreate-sync": "1"})
    assert ok.status_code == 200 and ok.json()["status"] == "saved"
    assert client.post("/sync", content=body, headers={"x-justcreate-sync": "1", "host": "localhost:8100"}).json()["status"] == "duplicate"


def test_sync_route_refuses_an_oversized_body_before_reading_it(client, sync):
    big = b"x" * (sync.max_message + 10)
    ack = client.post("/sync", content=big, headers={"x-justcreate-sync": "1"}).json()
    assert ack["status"] == "rejected" and "too large" in ack["error"]


def test_events_route_streams_new_images(client, sync):
    assert client.get("/events", headers={"host": "evil.test"}).status_code == 403
    with client.stream("GET", "/events") as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        lines = response.iter_lines()
        assert next(lines) == ": connected"
        threading.Timer(0.1, lambda: sync.handle(msg())).start()
        for line in lines:
            if line.startswith("data: "):
                event = json.loads(line[6:])
                break
    assert event["type"] == "image.saved" and event["image"]["page_title"] == "Example"
