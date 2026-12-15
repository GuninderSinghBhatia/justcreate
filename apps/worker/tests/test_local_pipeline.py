"""The AI pipeline on the desktop app's local store: worker/localdb.py (the Supabase-shaped adapter),
store migration 3, optional CLIP, the `design` job (one image's DESIGN.md from the fine-tuned model),
the pipeline thread and the board page's API (worker/ui_board.py)."""

import base64
import dataclasses
import io
import json
import sqlite3
import sys
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from worker import chatgpt_plan, config, design, embed, jobs, llm, measure, metrics, model_prompt, spec, vision
from worker.localdb import LOCAL_USER, LocalDB, LocalDBError
from worker.queue import SqliteQueue
from worker.store import LocalStore
from worker.sync import SyncService

from test_llm import BASE

UI = {"X-JustCreate-UI": "1"}


def page(color=(250, 250, 248), accent=(30, 90, 200), size=(320, 200), seed=0) -> bytes:
    img = Image.new("RGB", size, color)
    d = ImageDraw.Draw(img)
    d.rectangle((20, 20, 300, 60), fill=(20, 20, 20))
    d.rectangle((20 + seed, 120, 140 + seed, 160), fill=accent)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def capture(data: bytes, **extra) -> dict:
    return {"type": "capture", "id": extra.pop("id", "c1"), "image": {"data": base64.b64encode(data).decode()},
            "page_url": "https://example.com/", "page_title": extra.pop("title", "Example page"), **extra}


@pytest.fixture
def local(tmp_path):
    settings = dataclasses.replace(BASE, local_home=str(tmp_path), job_store="sqlite", measure_fonts=False,
                                   embeddings="off", job_db_path=str(tmp_path / "jobs.db"))
    store = LocalStore(tmp_path)
    queue = SqliteQueue(tmp_path / "jobs.db", settings)
    db = LocalDB(store)
    yield settings, store, queue, db
    queue.close()
    store.close()


# ---------- LocalDB ----------

def test_localdb_answers_the_queries_the_jobs_make(local):
    settings, store, queue, db = local
    sync = SyncService(store, settings)
    a = sync.handle(capture(page(), id="a"))["image_id"]
    b = sync.handle(capture(page(seed=40), id="b", title="Second"))["image_id"]
    board = store.inbox()["id"]

    refs = db.select("references", {"id": f"in.({a},{b})", "user_id": f"eq.{LOCAL_USER}", "select": "id,title,file_path,thumbnail_path"})
    assert {r["id"] for r in refs} == {a, b}
    ref = next(r for r in refs if r["id"] == a)
    assert ref["file_path"].startswith(LOCAL_USER + "/") and ref["thumbnail_path"] == ref["file_path"]
    assert jobs.owned_path(ref["file_path"], LOCAL_USER) == ref["file_path"]  # the jobs' own path check passes
    assert db.download(ref["file_path"]) == store.file_path(store.image(a)).read_bytes()
    assert [i["reference_id"] for i in db.select("board_items", {"board_id": f"eq.{board}", "select": "reference_id"})] == [a, b]

    db.insert("analyses", {"reference_id": a, "user_id": LOCAL_USER, "caption": "one", "raw": {"design_styles": ["Swiss"]},
                           "image_hash": "h1", "model_version": "m"}, upsert_on="reference_id")
    db.insert("analyses", {"reference_id": a, "tags": ["grid"]}, upsert_on="reference_id")  # merge, as PostgREST does
    row = db.select("analyses", {"reference_id": f"eq.{a}", "select": "caption,tags,picked:raw->design_styles"})[0]
    assert row == {"caption": "one", "tags": ["grid"], "picked": ["Swiss"]}
    assert db.select("analyses", {"image_hash": "eq.h1", "reference_id": f"neq.{a}", "select": "*"}) == []
    assert db.select("analyses", {"model_version": "eq.m", "select": "reference_id"}) == [{"reference_id": a}]

    c = db.insert("clusters", {"board_id": board, "user_id": LOCAL_USER, "name": "Swiss", "ai_name": "Swiss",
                               "summary": "grids", "status": "suggested", "source": "ai"})[0]
    db.insert("cluster_members", [{"cluster_id": c["id"], "reference_id": a, "user_id": LOCAL_USER, "score": 0.9},
                                  {"cluster_id": c["id"], "reference_id": b, "user_id": LOCAL_USER, "score": 0.4}])
    got = db.select("clusters", {"board_id": f"eq.{board}", "select": "id,name,status,source,cluster_members(reference_id,score)"})
    assert got[0]["name"] == "Swiss" and sorted(m["score"] for m in got[0]["cluster_members"]) == [0.4, 0.9]
    db.update("clusters", {"id": f"eq.{c['id']}"}, {"status": "rejected"})  # migration 3 allows it
    db.delete("clusters", {"id": f"in.({c['id']})"})
    assert db.select("clusters", {"select": "id"}) == [] and store.query("select * from cluster_images") == []

    db.update("boards", {"id": f"eq.{board}"}, {"clustered_at": "2026-12-13T00:00:00+00:00"})
    assert db.select("boards", {"id": f"eq.{board}", "select": "clustered_at"})[0]["clustered_at"].startswith("2026-12-13")


def test_localdb_design_specs_versions_json_paths_and_order(local):
    _, store, _, db = local
    board = store.inbox()["id"]
    assert spec.save_version(db, LOCAL_USER, board, "# v1", "draft", {"job_id": "j1"}) == 1
    assert spec.save_version(db, LOCAL_USER, board, "# v2", "generated", {"job_id": "j2", "cluster_id": "c9"}) == 2
    with pytest.raises(LocalDBError, match="23505"):  # what save_version retries on
        db.insert("design_specs", {"board_id": board, "version": 2, "markdown": "x", "kind": "draft", "sources": {}})
    assert spec.latest_spec(db, board)["markdown"] == "# v1"  # board-wide: sources.cluster_id is null
    assert spec.latest_spec(db, board, "c9")["markdown"] == "# v2"
    assert db.select("design_specs", {"board_id": f"eq.{board}", "sources->>job_id": "eq.j2", "select": "version"}) == [{"version": 2}]
    assert [r["version"] for r in db.select("design_specs", {"board_id": f"eq.{board}", "order": "version.desc", "select": "version"})] == [2, 1]


def test_localdb_files_stay_inside_the_home(local):
    _, store, _, db = local
    for bad in ("other-user/x.png", f"{LOCAL_USER}/../justcreate.db", f"{LOCAL_USER}/.incoming-x", f"{LOCAL_USER}/a/b.png"):
        with pytest.raises(LocalDBError):
            db.download(bad)
    with pytest.raises(LocalDBError, match="only thumbnails"):
        db.upload(f"{LOCAL_USER}/abc.png", b"x", "image/png")
    db.upload(f"{LOCAL_USER}/thumb-1.webp", b"webp", "image/webp")
    assert (store.home / "thumbs" / "thumb-1.webp").read_bytes() == b"webp"
    with pytest.raises(LocalDBError):
        db.update("references", {"id": "eq.x"}, {"title": "nope"})
    with pytest.raises(LocalDBError):
        db.select("jobs", {})


def test_store_migration_3_keeps_clusters_from_a_v2_file(tmp_path):
    from worker import store as store_mod

    path = tmp_path / store_mod.DB_NAME
    db = sqlite3.connect(path)
    for n, script in enumerate(store_mod.MIGRATIONS[:2], start=1):
        db.executescript(script)
        db.execute(f"pragma user_version={n}")
    now = "2026-12-01T00:00:00+00:00"
    db.execute("insert into boards values ('b1', 'Inbox', 1, ?, ?)", (now, now))
    db.execute("insert into images (id, sha256, path, mime, bytes, board_id, created_at) values ('i1', 's', 'library/s.png', 'image/png', 1, 'b1', ?)", (now,))
    db.execute("insert into clusters values ('c1', 'b1', 'Kept', 'ai', 'accepted', ?)", (now,))
    db.execute("insert into cluster_images values ('c1', 'i1')")
    db.commit()
    db.close()
    s = LocalStore(tmp_path)
    try:
        assert s.version == store_mod.SCHEMA_VERSION == 4
        assert s.clusters("b1") == [{"id": "c1", "board_id": "b1", "name": "Kept", "ai_name": "Kept", "summary": None,
                                     "source": "ai", "status": "accepted", "created_at": now, "image_ids": ["i1"]}]
        assert s.query("pragma foreign_key_check") == []
        s.execute("delete from images where id = 'i1'")  # the rebuilt table still cascades
        assert s.query("select * from cluster_images") == []
    finally:
        s.close()


def test_sqlite_queue_v2_file_gets_the_design_kind(tmp_path):
    from worker import queue as queue_mod

    path = tmp_path / "jobs.db"
    db = sqlite3.connect(path)
    db.executescript(queue_mod.SCHEMA.replace(", 'design'", ""))
    db.execute("insert into jobs (id, user_id, kind, reference_id, run_after, created_at, updated_at) "
               "values ('j1', 'u', 'analyze', 'r1', '2026-01-01', '2026-01-01', '2026-01-01')")
    db.execute("pragma user_version=2")
    db.commit()
    db.close()
    q = SqliteQueue(path, BASE)
    try:
        assert q.get("j1")["kind"] == "analyze"
        assert q.enqueue("u", "design", reference_id="r1") == "queued"
        assert q.enqueue("u", "design", reference_id="r1") == "already-queued"  # the open-job index came back
    finally:
        q.close()


# ---------- CLIP is optional ----------

def test_no_clip_when_turned_off_or_not_installed(monkeypatch):
    assert embed.get_clip(dataclasses.replace(BASE, embeddings="off")).version == "none"
    monkeypatch.setattr(embed, "_model", None)
    monkeypatch.setitem(sys.modules, "open_clip", None)  # import open_clip → ImportError
    clip = embed.get_clip(BASE)
    assert clip.version == "none" and clip.image(Image.new("RGB", (4, 4))) is None and clip.text("x") is None
    monkeypatch.setattr(embed, "_model", None)


# ---------- the whole pipeline, locally ----------

STYLE_WORDS = [["swiss", "grid", "minimal"], ["swiss", "grid", "typographic"], ["neo-brutalism", "bold", "loud"],
               ["neo-brutalism", "bold", "raw"], ["swiss", "grid", "clean"], ["neo-brutalism", "bold", "harsh"]]


def fake_analysis(tags: list[str]) -> vision.ReferenceAnalysis:
    return vision.ReferenceAnalysis(
        caption=" ".join(tags), summary="s", style_tags=tags, mood=[tags[-1]], design_styles=[],
        observed=vision.Observed(colors=[], typography=[], layout="", components=[], effects=[]),
        inferred=vision.Inferred(font_guesses=[], motion_hints=[], purpose=""))


def test_capture_to_analysis_clusters_and_design_md_on_the_local_store(local, monkeypatch):
    settings, store, queue, db = local
    settings = dataclasses.replace(settings, anthropic_api_key="sk-test")  # a provider, mocked below
    calls = iter(STYLE_WORDS)
    monkeypatch.setattr(vision, "analyze_with_llm", lambda s, image, ctx: fake_analysis(next(calls)))
    monkeypatch.setattr(jobs, "name_clusters", lambda s, groups, taken: [("Group", "A group.") for _ in groups])
    monkeypatch.setattr(jobs.refine, "refine", lambda s, clusters: None)  # no model review in this test
    monkeypatch.setattr(spec, "_with_fallback", lambda s, call: (None, None, "no model in tests", None))
    woken = []
    sync = SyncService(store, settings, queue=queue, analyze=True, on_queued=lambda: woken.append(1))
    ids = [sync.handle(capture(page(seed=i * 20), id=f"c{i}", title=f"Page {i}"))["image_id"] for i in range(6)]
    assert len(woken) == 6 and queue.counts()["pending"] == 6

    worker = jobs.Worker(settings, db, queue)
    worker.run_due()  # 6 analyses, then the board's first clustering (queued by the 6th)
    analyses = db.select("analyses", {"reference_id": "in.(" + ",".join(ids) + ")", "select": "reference_id,tags,observed"})
    assert len(analyses) == 6
    assert all(a["observed"]["measured"]["source"] == "pixels" for a in analyses)  # measured before the model call
    board = store.inbox()
    assert store.board(board["id"])["clustered_at"]
    clusters = db.select("clusters", {"board_id": f"eq.{board['id']}", "select": "name,cluster_members(reference_id)"})
    assert clusters, "tags alone (no CLIP) still group the board"
    assert {len(c["cluster_members"]) for c in clusters} <= {2, 3, 4}

    queue.enqueue(LOCAL_USER, "spec", board_id=board["id"], priority=10)
    worker.run_due()
    latest = spec.latest_spec(db, board["id"])
    assert latest and latest["markdown"].startswith("#")


def test_personal_chatgpt_model_saves_a_cluster_spec_and_surfaces_plan_errors(local, monkeypatch):
    settings, store, queue, db = local
    settings = dataclasses.replace(settings, local_store=True)
    sync = SyncService(store, settings, queue=queue, analyze=False)
    image_id = sync.handle(capture(page()))["image_id"]
    board_id = store.inbox()["id"]
    [cluster] = db.insert("clusters", {"board_id": board_id, "name": "Example", "status": "accepted", "source": "user"})
    db.insert("cluster_members", [{"cluster_id": cluster["id"], "reference_id": image_id, "score": 1}])
    params = {"cluster_id": cluster["id"], "spec_provider": "chatgpt", "spec_model": "gpt",
              "spec_account": "client"}

    def complete(home, account, model, system, content, timeout, on_text):
        assert home == store.home and account == "client" and model == "gpt"
        assert any(part["type"] == "input_image" for part in content)
        return json.dumps({key: "Model-written guidance." for key in spec.TITLE})

    monkeypatch.setattr(chatgpt_plan, "complete", complete)
    spec.run_spec_job(settings, db, LOCAL_USER, board_id, params)
    latest = spec.latest_spec(db, board_id, cluster["id"])
    assert "Model-written guidance." in latest["markdown"]
    [version] = db.select("design_specs", {"board_id": f"eq.{board_id}", "select": "sources"})
    assert version["sources"]["provider"] == "chatgpt"

    def quota(*_args):
        raise chatgpt_plan.PlanError("Check Manage usage.")

    monkeypatch.setattr(chatgpt_plan, "complete", quota)
    with pytest.raises(chatgpt_plan.PlanError, match="Manage usage"):
        spec.run_spec_job(settings, db, LOCAL_USER, board_id, params)
    assert spec.latest_spec(db, board_id, cluster["id"])["version"] == latest["version"]


@pytest.fixture
def endpoint(monkeypatch):
    """Mock OpenAI-compatible endpoint for the fine-tuned model; records requests."""
    state = {"replies": [], "requests": []}

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        state["requests"].append(body)
        status, payload = state["replies"].pop(0)
        if status >= 400:
            return httpx.Response(status, text=payload)
        if body.get("stream"):  # the design job streams (its text shows on the board page as it grows)
            chunks = [payload[i:i + 40] for i in range(0, len(payload), 40)]
            lines = [f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n\n" for c in chunks]
            lines.append(f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': state.get('finish_reason', 'stop')}]})}\n\ndata: [DONE]\n\n")
            return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"content": payload}, "finish_reason": state.get("finish_reason", "stop")}]})

    monkeypatch.setattr(llm, "_hf_client", httpx.Client(transport=httpx.MockTransport(handle)))
    return state


HF = dict(llm_provider="hf", hf_base_url="https://hf.test/v1", hf_api_key="jcg_x", hf_model="justcreate")
DOC = "---\nname: Example\ncolors:\n  canvas: \"#fafaf8\"\n---\n\n## Overview\n\nCalm.<script>alert(1)</script>\n"


def test_design_job_sends_screenshot_and_measured_json_like_training(local, endpoint):
    settings, store, queue, db = local
    settings = dataclasses.replace(settings, **HF)
    sync = SyncService(store, settings)
    dom = {"version": 1, "source": "dom", "scope": "viewport", "colors": {"canvas": "#fafaf8", "ink": "#141414"},
           "fonts": {"body": {"family": "Inter", "size": 16, "weight": 400}}}
    image_id = sync.handle(capture(page(size=(1600, 900)), measured=dom))["image_id"]
    queue.enqueue(LOCAL_USER, "design", reference_id=image_id)
    endpoint["replies"] = [(200, "<think>hm</think>```markdown\n" + DOC + "```")]
    jobs.Worker(settings, db, queue).run_due()

    sent = endpoint["requests"][0]
    assert sent["stream"] is True
    assert sent["model"] == "justcreate" and [m["role"] for m in sent["messages"]] == ["user"]  # no system prompt
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}  # as in training and its eval
    assert sent["repetition_penalty"] == settings.hf_repetition_penalty == 1.10  # no greedy repetition loops
    assert sent["max_tokens"] == settings.hf_max_tokens
    image_part, text_part = sent["messages"][0]["content"]
    assert image_part["type"] == "image_url" and text_part["text"].startswith(model_prompt.HEAD)
    # The v3 training input, exactly: site name from the title, the page's origin, measured values.
    assert text_part["text"] == design.prompt(measure.from_dom(dom), {"title": "Example page", "url": "https://example.com/", "dom": dom})
    assert "Write the DESIGN.md for Example page (https://example.com):" in text_part["text"]
    jpeg = Image.open(io.BytesIO(base64.b64decode(image_part["image_url"]["url"].split(",", 1)[1])))
    assert max(jpeg.size) == design.MAX_SIDE  # 1600 × 900 → 768 on the longest side, as in training
    saved = db.select("image_designs", {"reference_id": f"eq.{image_id}", "select": "*"})[0]
    assert saved["kind"] == "generated" and saved["model"] == "justcreate" and saved["fallback_from"] is None
    assert saved["markdown"].startswith("---\nname: Example") and "<script" not in saved["markdown"]


def test_design_falls_back_then_drafts_from_measured_values(local, endpoint):
    settings, store, queue, db = local
    settings = dataclasses.replace(settings, **HF)
    m = measure.from_dom({"version": 1, "source": "dom", "scope": "viewport", "colors": {"canvas": "#ffffff", "cta": "#0067b8"},
                          "fonts": {"heading": {"family": "Segoe UI", "size": 32, "weight": 600}},
                          "rounded": {"sm": 4}, "spacing": {"md": 16}})
    endpoint["replies"] = [(400, "bad request")]  # not retried; no online provider set → draft
    metrics.reset()
    md, model, kind, fallback_from = design.write(settings, Image.new("RGB", (100, 80), "white"), m, context={"title": 'A "quoted" title', "host": "x.com"})
    assert (model, kind, fallback_from) == ("draft-v1", "draft", "hf")
    assert metrics.snapshot()["fallbacks"] == {"design": 1}
    assert 'name: "A \\"quoted\\" title"' in md and 'cta: "#0067b8"' in md and "fontFamily: \"Segoe UI\"" in md
    assert "sm: 4px" in md and "md: 16px" in md and "## Colors" in md


def test_design_cut_off_reply_falls_back(local, endpoint):
    """A reply stopped at max_tokens is no complete DESIGN.md: the next model writes it instead."""
    settings, store, queue, db = local
    settings = dataclasses.replace(settings, **HF)
    endpoint["replies"] = [(200, DOC)]
    endpoint["finish_reason"] = "length"
    metrics.reset()
    written = design.write(settings, Image.new("RGB", (100, 80), "white"), None)
    assert written.kind == "draft" and written.fallback_from == "hf"
    assert metrics.snapshot()["llm"]["hf"]["truncated"] == 1


def test_tall_page_is_cropped_like_training():
    img = design.model_image(Image.new("RGB", (1280, 6000), "white"))
    assert img.size == (393, 768)  # top 1280 × 2500 (1024:2000), longest side 768


# ---------- the desktop app: pipeline thread + board page ----------

@pytest.fixture
def desktop_app(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from worker import desktop

    monkeypatch.setattr(config, "ROOT", tmp_path / "no-repo")
    for name in ("LLM_PROVIDER", "HF_BASE_URL", "HF_MODEL", "HF_API_KEY", "ANTHROPIC_API_KEY", "GROQ_API_KEY",
                 "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JUSTCREATE_HOME", str(tmp_path))
    settings = dataclasses.replace(config.load_settings(require_supabase=False), local_home=str(tmp_path),
                                   local_store=True, job_store="sqlite", job_db_path=str(tmp_path / "jobs.db"),
                                   measure_fonts=False, embeddings="off", llm_cache_path=None)
    app = desktop.create_app(settings, "tok", tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1:1")
    path = client.post("/ui/session", headers={"X-JustCreate-Sync": "tok"}).json()["path"]
    assert client.get(path).status_code == 200
    yield app, client
    app.state.pipeline.stop()
    app.state.store.close()


def wait_for(check, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if out := check():
            return out
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_desktop_app_analyses_captures_and_serves_the_board_page(desktop_app):
    app, client = desktop_app
    app.state.pipeline.poll = 0.05
    app.state.pipeline.start()
    sync = client.post("/sync", json=capture(page()), headers={"X-JustCreate-Sync": "tok"}).json()
    assert sync["status"] == "saved"
    image_id = sync["image_id"]
    boards = client.get("/ui/api/boards", headers=UI).json()["boards"]
    inbox = boards[0]["id"]
    wait_for(lambda: client.get(f"/ui/api/boards/{inbox}", headers=UI).json()["images"][0]["analysed"])

    detail = client.get(f"/ui/api/images/{image_id}", headers=UI).json()
    assert detail["analysis"]["model_version"] == "heuristic-v1"  # no key set: fallback tags
    assert detail["analysis"]["measured"]["colors"]["canvas"]
    assert client.get(f"/ui/img/{image_id}").headers["content-type"] == "image/png"
    assert client.get(f"/ui/img/{image_id}", cookies={"jc_ui": "nope"}).status_code == 401

    # One image's DESIGN.md: no model set up → a draft from the measured values.
    assert client.post(f"/ui/api/images/{image_id}/design", json={}, headers=UI).json()["status"] == "queued"
    design_md = wait_for(lambda: client.get(f"/ui/api/images/{image_id}", headers=UI).json()["design"])
    assert design_md["kind"] == "draft" and design_md["markdown"].startswith("---")

    # Boards: new, move by drag, rename, design.md, export, jobs, delete.
    other = client.post("/ui/api/boards", json={"name": "  Landing pages "}, headers=UI).json()["board"]
    assert other["name"] == "Landing pages"
    assert client.post(f"/ui/api/images/{image_id}/move", json={"board_id": other["id"]}, headers=UI).json()["ok"]
    assert client.post(f"/ui/api/boards/{other['id']}/rename", json={"name": "Heroes"}, headers=UI).json()["ok"]
    assert client.post(f"/ui/api/boards/{other['id']}/spec", json={}, headers=UI).json()["status"] == "queued"
    spec_md = wait_for(lambda: client.get(f"/ui/api/boards/{other['id']}/spec", headers=UI).json()["spec"])
    assert spec_md["markdown"].startswith("# ")
    board = client.get(f"/ui/api/boards/{other['id']}", headers=UI).json()
    assert board["board"]["name"] == "Heroes" and board["specs"][0]["version"] == 1 and board["images"][0]["has_design"]
    export = client.get(f"/ui/api/boards/{other['id']}/export", headers=UI)
    assert export.status_code == 200 and export.content[:2] == b"PK"
    listed = client.get("/ui/api/jobs", headers=UI).json()
    assert {j["kind"] for j in listed["jobs"]} >= {"analyze", "design", "spec"} and listed["counts"]["failed"] == 0
    assert client.post(f"/ui/api/boards/{inbox}/delete", headers=UI).status_code == 400  # not the Inbox
    assert client.post(f"/ui/api/boards/{other['id']}/delete", headers=UI).json()["ok"]
    assert client.get(f"/ui/api/images/{image_id}", headers=UI).json()["image"]["board_id"] == inbox

    assert client.post(f"/ui/api/images/{image_id}/delete", headers=UI).json()["ok"]
    assert client.get(f"/ui/api/images/{image_id}", headers=UI).status_code == 404
    assert not list((app.state.store.home / "library").iterdir())


def test_board_api_needs_the_session_and_validates(desktop_app):
    app, client = desktop_app
    assert client.get("/ui/api/boards").status_code == 401  # no X-JustCreate-UI header
    assert client.get("/ui/api/boards", headers=UI, cookies={"jc_ui": "x"}).status_code == 401
    assert client.post("/ui/api/boards", json={"name": "   "}, headers=UI).status_code == 400
    assert client.post("/ui/api/boards/nope/cluster", headers=UI).status_code == 404
    assert client.post("/ui/api/clusters/nope", json={"status": "accepted"}, headers=UI).status_code == 404
    assert client.post("/ui/api/jobs/nope/retry", headers=UI).status_code == 404
    assert client.get("/ui/board.js").status_code == 200
    assert client.get("/ui/api/boards", headers={**UI, "host": "evil.test"}).status_code == 403


def test_design_job_drops_repetition_penalty_an_endpoint_refuses(local, endpoint):
    settings, store, queue, db = local
    settings = dataclasses.replace(settings, **HF)
    image_id = SyncService(store, settings).handle(capture(page()))["image_id"]
    queue.enqueue(LOCAL_USER, "design", reference_id=image_id)
    endpoint["replies"] = [(400, '{"error": "unknown field: repetition_penalty"}'), (200, DOC), (200, DOC)]
    jobs.Worker(settings, db, queue).run_due()

    first, second = endpoint["requests"][:2]
    assert first["repetition_penalty"] == 1.10 and "repetition_penalty" not in second
    assert db.select("image_designs", {"reference_id": f"eq.{image_id}", "select": "*"})[0]["kind"] == "generated"


def test_remeasure_fonts_fills_analyses_measured_without_fonts(local, monkeypatch):
    """Images analysed by a build without OCR get their fonts measured afterwards; the rest is kept."""
    settings, store, queue, db = local
    sync = SyncService(store, settings)
    a = sync.handle(capture(page(), id="a"))["image_id"]
    b = sync.handle(capture(page(seed=40), id="b", title="Second"))["image_id"]
    no_fonts = measure.Measured(source="pixels", scope="image", units="image px", colors={"canvas": "#fafaf8"})
    with_fonts = no_fonts.model_copy(update={"fonts": {"body": measure.MeasuredFont(similar_to=["Inter"], size=16)}})
    db.insert("analyses", {"reference_id": a, "user_id": LOCAL_USER, "caption": "one",
                           "observed": {"measured": no_fonts.model_dump(), "note": "kept"}}, upsert_on="reference_id")
    db.insert("analyses", {"reference_id": b, "user_id": LOCAL_USER, "observed": {"measured": with_fonts.model_dump()}},
              upsert_on="reference_id")
    calls = []

    def fake_measure(image, dom=None, *, fonts=True):
        calls.append(fonts)
        return no_fonts.model_copy(update={"fonts": {"heading": measure.MeasuredFont(similar_to=["Lora"], size=40)}})

    monkeypatch.setattr(measure, "ocr_available", lambda: True)
    monkeypatch.setattr(measure, "measure", fake_measure)
    assert jobs.remeasure_fonts(db, LOCAL_USER) == {"checked": 2, "updated": 1, "skipped": 1}
    assert calls == [True]  # only the analysis without fonts, with OCR on
    row = db.select("analyses", {"reference_id": f"eq.{a}", "select": "caption,observed"})[0]
    assert row["caption"] == "one" and row["observed"]["note"] == "kept"
    assert row["observed"]["measured"]["fonts"]["heading"]["similar_to"] == ["Lora"]
    assert row["observed"]["measured"]["colors"] == {"canvas": "#fafaf8"}  # colours as they were


def test_remeasure_fonts_needs_ocr(local, monkeypatch):
    settings, store, queue, db = local
    monkeypatch.setattr(measure, "ocr_available", lambda: False)
    with pytest.raises(RuntimeError, match="OCR"):
        jobs.remeasure_fonts(db, LOCAL_USER)
