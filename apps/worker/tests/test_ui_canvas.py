"""The canvas board's local API (worker/ui_canvas.py): what the web app's board gets from Supabase and
its server actions, answered by the desktop app."""

import gzip
import json
from dataclasses import replace

import pytest

from test_local_pipeline import UI, capture, desktop_app, page  # noqa: F401 - desktop_app is a fixture
from worker import chatgpt_plan, design, generation, llm, network, spec, ui_canvas

TOK = {"X-JustCreate-Sync": "tok"}


def save(client, board, document, items, removed=(), **kw):
    body = json.dumps({"document": {"type": "excalidraw", "elements": document}, "items": items, "removed": list(removed)})
    return client.put(f"/ui/api/canvas/{board}", content=body, headers={**UI, **kw.pop("headers", {})}, **kw)


def act(client, name, *args):
    return client.post(f"/ui/api/act/{name}", json={"args": list(args)}, headers=UI)


def test_canvas_places_new_captures_saves_the_scene_and_keeps_removed_images_in_the_library(desktop_app):
    _, client = desktop_app
    a = client.post("/sync", json=capture(page(), id="a"), headers=TOK).json()["image_id"]
    b = client.post("/sync", json=capture(page(seed=40), id="b"), headers=TOK).json()["image_id"]

    data = client.get("/ui/api/canvas", headers=UI).json()
    board = data["board"]["id"]
    assert data["board"]["is_inbox"] and data["board"]["document"] is None
    assert {i["reference_id"] for i in data["items"]} == {a, b}
    assert all(i["w"] > 0 and i["h"] > 0 for i in data["items"])
    ref = next(r for r in data["references"] if r["id"] == a)
    assert ref["imageUrl"] == f"/ui/img/{a}" and ref["fileUrl"].endswith("?full=1") and ref["labels"] == []
    # Places are kept: the same spot on the next load.
    again = client.get("/ui/api/canvas", headers=UI).json()["items"]
    assert {(i["reference_id"], i["x"], i["y"]) for i in again} == {(i["reference_id"], i["x"], i["y"]) for i in data["items"]}

    # b deleted on the canvas: off the board, still in the library.
    r = save(client, board, [{"id": "e1", "type": "rectangle"}], [{"referenceId": a, "x": 5, "y": 6, "w": 300, "h": 200, "z": 1}],
             removed=[b])
    assert r.json() == {"ok": True, "added": 0, "removed": 1, "skipped": 0}
    data = client.get("/ui/api/canvas", headers=UI).json()
    assert [i["reference_id"] for i in data["items"]] == [a] and data["items"][0]["x"] == 5
    assert data["board"]["document"]["elements"] == [{"id": "e1", "type": "rectangle"}]
    assert {r["id"] for r in client.get("/ui/api/library?view=inbox", headers=UI).json()["references"]} == {b}
    assert len(client.get("/ui/api/library", headers=UI).json()["references"]) == 2

    # Put back from the References sidebar (dropped on the canvas), in a gzipped save as big boards are sent.
    body = gzip.compress(json.dumps({"document": {"type": "excalidraw", "elements": []}, "removed": [],
                                     "items": [{"referenceId": i, "x": 0, "y": 0, "w": 10, "h": 10, "z": 0} for i in (a, b)]}).encode())
    r = client.put(f"/ui/api/canvas/{board}", content=body, headers={**UI, "X-Body-Encoding": "gzip"})
    assert r.json()["added"] == 1
    assert len(client.get("/ui/api/canvas", headers=UI).json()["items"]) == 2

    assert save(client, board, "nope", []).status_code == 400  # type: ignore[arg-type]
    assert client.put(f"/ui/api/canvas/{board}", content=b"{}", headers=UI).status_code == 400
    assert save(client, "no-such-board", [], []).status_code == 404


def test_actions_edit_references_and_clusters_and_save_design_md_versions(desktop_app):
    _, client = desktop_app
    a = client.post("/sync", json=capture(page(), id="a"), headers=TOK).json()["image_id"]
    b = client.post("/sync", json=capture(page(seed=40), id="b"), headers=TOK).json()["image_id"]
    board = client.get("/ui/api/canvas", headers=UI).json()["board"]["id"]

    assert act(client, "updateReference", a, {"title": " Hero ", "note": "big type", "labels": ["Dark", "dark", " grid "]}).json() == {"ok": None}
    ref = next(r for r in client.get("/ui/api/canvas", headers=UI).json()["references"] if r["id"] == a)
    assert (ref["title"], ref["note"], ref["labels"]) == ("Hero", "big type", ["dark", "grid"])
    assert [r["id"] for r in client.get("/ui/api/library?q=hero", headers=UI).json()["references"]] == [a]

    act(client, "createManualCluster", board, "Mine", [a, "not-an-image"])
    act(client, "createManualCluster", board, "Other", [b])
    clusters = client.get("/ui/api/canvas", headers=UI).json()["clusters"]
    mine = next(c for c in clusters if c["name"] == "Mine")
    other = next(c for c in clusters if c["name"] == "Other")
    assert [m["reference_id"] for m in mine["members"]] == [a] and mine["status"] == "accepted"

    assert act(client, "saveSpecEdit", board, "# Other v1", other["id"]).json() == {"ok": 1}
    assert act(client, "saveSpecEdit", board, "# Mine v2", mine["id"]).json() == {"ok": 2}
    act(client, "renameCluster", mine["id"], "Mine renamed")
    act(client, "mergeClusters", [mine["id"], other["id"]])  # Other's design.md joins Mine's line
    clusters = client.get("/ui/api/canvas", headers=UI).json()["clusters"]
    assert [c["name"] for c in clusters] == ["Mine renamed"]
    assert {m["reference_id"] for m in clusters[0]["members"]} == {a, b}

    spec = client.get(f"/ui/api/spec-page?c={mine['id']}", headers=UI).json()
    assert spec["markdown"] == "# Mine v2" and [v["version"] for v in spec["versions"]] == [2, 1]
    assert spec["scope"]["name"] == "Mine renamed" and spec["scope"]["size"] == 2
    assert spec["refs"][a.replace("-", "")[:6]]["thumb"] == f"/ui/img/{a}"
    assert client.get(f"/ui/api/spec-page?c={mine['id']}&v=1", headers=UI).json()["markdown"] == "# Other v1"

    assert act(client, "regenerateSection", board, "nope").json() == {"error": "Unknown section"}
    assert act(client, "setClusterStatus", "missing", "accepted").json() == {"error": "Cluster not found"}
    act(client, "deleteCluster", mine["id"])
    assert client.get("/ui/api/canvas", headers=UI).json()["clusters"] == []
    assert client.get("/ui/api/spec-page", headers=UI).json()["versions"] == []  # its versions went with it

    made = act(client, "createBoard", "Landing pages").json()["ok"]
    act(client, "addReferencesToBoard", made["id"], [a])
    moved = client.get(f"/ui/api/canvas?board={made['id']}", headers=UI).json()
    assert [r["id"] for r in moved["references"]] == [a] and moved["board"]["name"] == "Landing pages"
    act(client, "deleteReference", b)
    assert len(client.get("/ui/api/library", headers=UI).json()["references"]) == 1

    assert client.post("/ui/api/act/nope", json={"args": []}, headers=UI).status_code == 404
    assert client.post("/ui/api/act/renameBoard", json={"args": [1, 2, 3, 4]}, headers=UI).status_code == 400


def test_upload_saves_an_image_on_the_open_board(desktop_app):
    _, client = desktop_app
    other = act(client, "createBoard", "Moodboard").json()["ok"]["id"]
    r = client.post(f"/ui/api/upload?board={other}&name=Dropped", content=page(),
                    headers={**UI, "Content-Type": "application/octet-stream"})
    ref = r.json()["reference"]
    assert ref["title"] == "Dropped" and ref["imageUrl"] == f"/ui/img/{ref['id']}"
    assert [r["id"] for r in client.get(f"/ui/api/canvas?board={other}", headers=UI).json()["references"]] == [ref["id"]]
    assert client.post("/ui/api/upload", content=b"not an image", headers=UI).status_code == 400


def test_model_choices_reach_the_writer_and_saved_documents_show_it(desktop_app, monkeypatch):
    app, client = desktop_app
    image = client.post("/sync", json=capture(page()), headers=TOK).json()["image_id"]
    worker = app.state.pipeline.worker
    worker.run_due()  # analyse without external credentials
    settings = replace(app.state.settings, anthropic_api_key="test-key")
    app.state.settings = settings
    app.state.pipeline.use(settings)
    board = client.get("/ui/api/canvas", headers=UI).json()["board"]["id"]
    monkeypatch.setattr(chatgpt_plan, "profile", lambda home: {
        "connected": True, "account": "test-account", "models": [{"id": "gpt-test", "label": "GPT Test"}],
    })
    monkeypatch.setattr(generation, "_claude_models", lambda key, period: (("claude-test", "Claude Test"),))
    monkeypatch.setattr(network, "reachable", lambda *args: True)

    def write_image(settings, task, system, text, schema, images, *, route, on_text):
        assert route == llm.Route("chatgpt", "gpt-test", "test-account") and images
        return design.DesignDoc(markdown="# Reference")

    def write_spec(settings, task, system, text, schema, *, route, **kwargs):
        assert route == llm.Route("anthropic", "claude-test")
        return schema(**{key: "Guidance" for key in schema.model_fields})

    monkeypatch.setattr(llm, "structured", write_image)
    monkeypatch.setattr(spec, "structured", write_spec)
    path = f"/ui/api/images/{image}"
    image_page = client.get(path, headers=UI).json()
    spec_page = client.get("/ui/api/spec-page", headers=UI).json()
    assert {o["id"] for o in image_page["generationModels"]} == {"chatgpt:gpt-test", "anthropic:claude-test"}
    assert spec_page["generationModels"] == image_page["generationModels"]
    assert client.post(f"{path}/design", json={"model": "chatgpt:unknown"}, headers=UI).status_code == 400
    assert client.post(f"{path}/design", json={"model": "chatgpt:gpt-test"}, headers=UI).json()["status"] == "queued"
    assert client.get(path, headers=UI).json()["job"]["model"] == "gpt-test"
    assert act(client, "generateSpec", board, [], None, False, "anthropic:claude-test").json() == {"ok": "queued"}
    worker.run_due()
    assert client.get(path, headers=UI).json()["design"]["model"] == "gpt-test"
    assert client.get("/ui/api/spec-page", headers=UI).json()["version"]["model"] == "claude-test"


def test_board_page_needs_the_session_and_stays_inside_its_folder(desktop_app, tmp_path, monkeypatch):
    app, client = desktop_app
    assert client.get("/ui/api/canvas").status_code == 401  # no X-JustCreate-UI header
    assert client.get("/board/spec?c=1", follow_redirects=False).headers["location"] == "/ui/board/spec?c=1"

    from fastapi.testclient import TestClient

    stranger = TestClient(app, base_url="http://127.0.0.1:1")
    assert stranger.get("/ui/board").status_code == 401
    assert stranger.get("/ui/board/assets/x.js").status_code == 401
    if (ui_canvas.APP_DIR / "index.html").exists():
        r = client.get("/ui/board")
        assert r.status_code == 200 and "unsafe-inline" in r.headers["content-security-policy"]
        assert "script-src 'self';" in r.headers["content-security-policy"]  # still no inline scripts
    assert client.get("/ui/board/..%2f..%2fui.py").status_code == 404
    assert client.get("/ui/board/missing.js").status_code == 404


def test_store_migration_4_keeps_every_image_on_its_board(tmp_path):
    import sqlite3

    from worker import store as store_mod

    db = sqlite3.connect(tmp_path / store_mod.DB_NAME)
    for script in store_mod.MIGRATIONS[:3]:
        db.executescript(script)
    db.execute("insert into boards (id, name, is_inbox, created_at, updated_at) values ('b', 'Inbox', 1, 't', 't')")
    db.execute("insert into images (id, sha256, path, mime, bytes, board_id, created_at) values ('i', 's', 'p', 'image/png', 1, 'b', 't')")
    db.execute("pragma user_version=3")
    db.commit()
    db.close()
    s = store_mod.LocalStore(tmp_path)
    try:
        assert s.version == store_mod.SCHEMA_VERSION == 4
        assert s.query("select on_board, labels from images") == [{"on_board": 1, "labels": None}]
    finally:
        s.close()


@pytest.mark.parametrize("boxes", [[], [{"x": 0, "y": 0, "w": 280, "h": 200}]])
def test_free_spot_never_overlaps(boxes):
    import random

    rng = random.Random(1)
    for _ in range(20):
        x, y = ui_canvas.free_spot(boxes, 280, 210, rng)
        box = {"x": x, "y": y, "w": 280, "h": 210}
        assert not any(b["x"] < box["x"] + box["w"] and box["x"] < b["x"] + b["w"] and b["y"] < box["y"] + box["h"]
                       and box["y"] < b["y"] + b["h"] for b in boxes)
        boxes = boxes + [box]
