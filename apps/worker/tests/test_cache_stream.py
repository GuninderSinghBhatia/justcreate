"""Phase 4: the LLM response cache, SSE streaming from the HF endpoint, and the partial design.md a
running spec job shows."""

import json
import sqlite3
from dataclasses import replace

import httpx
import pytest
from PIL import Image
from test_llm import HF, Names
from test_spec import A, B, C, board
from worker import cache, llm, spec
from worker.jobs import Worker
from worker.llm import Route, structured
from worker.queue import SCHEMA, SqliteQueue

ROUTE = Route("hf", "jc/qwen-ft")


@pytest.fixture
def cached(tmp_path):
    cache.reset()
    yield replace(HF, llm_cache_path=str(tmp_path / "llm_cache.db"))
    cache.reset()


@pytest.fixture
def endpoint(monkeypatch):
    """Mock chat-completions endpoint. `replies`: (status, content) for plain calls, or
    ("sse", [lines]) for a stream. Requests (bodies + headers) are recorded."""
    state = {"replies": [], "requests": [], "headers": []}

    def handle(request: httpx.Request) -> httpx.Response:
        state["requests"].append(json.loads(request.content))
        state["headers"].append(dict(request.headers))
        status, payload = state["replies"].pop(0)
        if status == "sse":
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="".join(f"{line}\n" for line in payload).encode())
        if status >= 400:
            return httpx.Response(status, text=payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": payload}, "finish_reason": "stop"}]})

    monkeypatch.setattr(llm, "_hf_client", httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(llm, "_hf_schema_mode", None)
    return state


def sse(*deltas: str, finish: str | None = "stop", done: bool = True) -> list[str]:
    lines = [": keep-alive", ""]
    for n, d in enumerate(deltas):
        last = n == len(deltas) - 1
        chunk = {"choices": [{"delta": {"content": d}, "finish_reason": finish if last else None}]}
        lines += [f"data: {json.dumps(chunk)}", ""]
    return lines + (["data: [DONE]", ""] if done else [])


# ---------- cache ----------

def test_same_inputs_come_from_the_cache(cached, endpoint):
    endpoint["replies"] = [(200, '{"name": "Swiss", "summary": "grids"}'), (200, '{"name": "Other", "summary": "x"}')]
    first = structured(cached, "naming", "sys", "hello", Names, route=ROUTE)
    again = structured(cached, "naming", "sys", "hello", Names, route=ROUTE)
    assert first == again == Names(name="Swiss", summary="grids")
    assert len(endpoint["requests"]) == 1 and cache.stats == {"hits": 1, "misses": 1}
    assert structured(cached, "naming", "sys", "different prompt", Names, route=ROUTE).name == "Other"
    assert len(endpoint["requests"]) == 2


def test_key_covers_model_schema_tokens_and_images():
    base = ("hf", "m", "spec", "sys", "text", Names, None, None)
    k = cache.key(*base)
    assert k == cache.key(*base)
    red, blue = Image.new("RGB", (8, 8), "red"), Image.new("RGB", (8, 8), "blue")
    variants = [("hf", "m2", *base[2:]), (*base[:5], spec.SectionText, None, None), (*base[:7], 900),
                (*base[:6], [red], None)]
    keys = {cache.key(*v) for v in variants} | {k, cache.key(*base[:6], [blue], None)}
    assert len(keys) == len(variants) + 2  # every change is a different key
    assert cache.key(*base[:6], [red], None) == cache.key(*base[:6], [Image.new("RGB", (8, 8), "red")], None)


def test_entries_expire_and_old_shapes_are_ignored(tmp_path):
    now = [1000.0]
    store = cache.Store(str(tmp_path / "c.db"), clock=lambda: now[0])
    store.put("k", "hf", "m", '{"name": "a", "summary": "b"}')
    assert store.get("k", ttl_seconds=60) is not None
    now[0] += 61
    assert store.get("k", ttl_seconds=60) is None  # expired: gone
    store.put("k2", "hf", "m", "{}")
    now[0] += 100
    assert store.purge(ttl_seconds=60) == 1
    store.close()


def test_an_answer_stored_under_an_older_schema_is_asked_again(cached, endpoint):
    k = cache.key("hf", ROUTE.model, "naming", "sys", "hi", Names, None, None)
    cache._store(cached).put(k, "hf", ROUTE.model, '{"title": "old shape"}')
    endpoint["replies"] = [(200, '{"name": "New", "summary": "s"}')]
    assert structured(cached, "naming", "sys", "hi", Names, route=ROUTE).name == "New"


def test_regenerate_skips_the_cache_but_its_retries_and_later_calls_reuse_it(cached, endpoint):
    endpoint["replies"] = [(200, '{"name": "First", "summary": "s"}'), (200, '{"name": "Fresh", "summary": "s"}')]
    assert structured(cached, "naming", "sys", "hi", Names, route=ROUTE).name == "First"
    with cache.fresh("job-1"):
        assert structured(cached, "naming", "sys", "hi", Names, route=ROUTE).name == "Fresh"  # asked again
        assert structured(cached, "naming", "sys", "hi", Names, route=ROUTE).name == "Fresh"  # same job: reused
    assert structured(cached, "naming", "sys", "hi", Names, route=ROUTE).name == "Fresh"  # plain entry refreshed
    assert len(endpoint["requests"]) == 2


def test_cache_off_without_a_path_or_ttl(endpoint):
    endpoint["replies"] = [(200, '{"name": "a", "summary": "b"}')] * 2
    off = replace(HF, llm_cache_path="unused", llm_cache_ttl_days=0)
    for settings in (HF, off):  # HF: no path (the dataclass default, as in every other test)
        structured(settings, "naming", "sys", "hi", Names, route=ROUTE)
    assert len(endpoint["requests"]) == 2


def test_a_failed_call_is_not_cached(cached, endpoint):
    endpoint["replies"] = [(400, "bad request"), (200, '{"name": "ok", "summary": "s"}')]
    with pytest.raises(llm.HFError):
        structured(cached, "naming", "sys", "hi", Names, route=ROUTE)
    assert structured(cached, "naming", "sys", "hi", Names, route=ROUTE).name == "ok"


def test_spec_jobs_run_fresh_on_regenerate_and_section_rewrites(monkeypatch):
    seen = []
    monkeypatch.setattr(spec, "_run_spec_job", lambda *a: seen.append(cache._salt.get()))
    for params in ({}, {"fresh": True}, {"section": "palette"}):
        spec.run_spec_job(HF, None, "u", "b", params, "job-9")
    assert seen == [None, "job-9", "job-9"]


# ---------- streaming ----------

def test_hf_streams_and_reports_text_as_it_grows(endpoint):
    endpoint["replies"] = [("sse", sse('{"name": "Sw', 'iss", "summary"', ': "grids"}'))]
    seen = []
    out = structured(HF, "spec", "sys", "hi", Names, route=ROUTE, on_text=seen.append)
    assert out == Names(name="Swiss", summary="grids")
    assert seen == ['{"name": "Sw', '{"name": "Swiss", "summary"', '{"name": "Swiss", "summary": "grids"}']
    assert endpoint["requests"][0]["stream"] is True
    assert endpoint["headers"][0]["accept"] == "text/event-stream"


def test_no_callback_no_stream(endpoint):
    endpoint["replies"] = [(200, '{"name": "a", "summary": "b"}')]
    structured(HF, "spec", "sys", "hi", Names, route=ROUTE)
    assert "stream" not in endpoint["requests"][0]


def test_a_cut_off_stream_is_retried_with_the_same_idempotency_key(endpoint):
    endpoint["replies"] = [("sse", sse('{"name": "Sw', finish=None, done=False)),
                           ("sse", sse('{"name": "Swiss", "summary": "s"}'))]
    seen = []
    assert structured(HF, "spec", "sys", "hi", Names, route=ROUTE, on_text=seen.append).name == "Swiss"
    assert len(endpoint["requests"]) == 2
    assert endpoint["headers"][0]["idempotency-key"] == endpoint["headers"][1]["idempotency-key"]
    assert seen[-1] == '{"name": "Swiss", "summary": "s"}'  # the retry starts its text over


def test_stream_errors(endpoint):
    endpoint["replies"] = [(503, "loading")]
    with pytest.raises(llm.HFError, match="503"):
        structured(replace(HF, llm_max_retries=0), "spec", "sys", "hi", Names, route=ROUTE, on_text=lambda t: None)
    endpoint["replies"] = [("sse", [f"data: {json.dumps({'error': {'message': 'overloaded'}})}", ""])]
    with pytest.raises(llm.HFError, match="overloaded"):
        structured(replace(HF, llm_max_retries=0), "spec", "sys", "hi", Names, route=ROUTE, on_text=lambda t: None)


def test_bad_streamed_json_is_asked_once_more(endpoint):
    endpoint["replies"] = [("sse", sse("not json")), ("sse", sse('{"name": "ok", "summary": "s"}'))]
    assert structured(HF, "spec", "sys", "hi", Names, route=ROUTE, on_text=lambda t: None).name == "ok"


def test_a_broken_progress_callback_does_not_break_the_call(endpoint):
    endpoint["replies"] = [("sse", sse('{"name": "a", ', '"summary": "b"}'))]

    def boom(text):
        raise ValueError("ui gone")

    assert structured(HF, "spec", "sys", "hi", Names, route=ROUTE, on_text=boom).name == "a"


def test_partial_fields_reads_a_json_object_still_being_written():
    raw = '<think>plan</think>{"direction": "Dark \\"neon\\"\\nline two", "palette": "| a | b |\\n| c'
    assert spec.partial_fields(raw, ["direction", "palette", "typography"]) == {
        "direction": 'Dark "neon"\nline two', "palette": "| a | b |\n| c"}
    assert spec.partial_fields('{"palette": "pink \\u00e9 and \\u00', ["palette"]) == {"palette": "pink é and "}
    assert spec.partial_fields('{"palette": "ends on a backslash \\', ["palette"]) == {"palette": "ends on a backslash "}
    assert spec.partial_fields('{"pal', ["palette"]) == {}
    assert spec.partial_fields("<think>still thinking", ["palette"]) == {}


def test_generate_sections_streams_a_partial_document(monkeypatch):
    b = board()

    def fake(settings, task, system, prompt, schema, images=None, route=None, max_tokens=None, on_text=None):
        on_text(f'{{"direction": "Neon on black [ref:{b.short[A]}] [ref:deadbeef]", "palette": "Pink')
        return schema(**{k: "x" for k in schema.model_fields})

    monkeypatch.setattr(spec, "structured", fake)
    monkeypatch.setattr(spec, "load_images", lambda db, board: [])
    shown = []
    spec.generate_sections(HF, None, replace(b, groups=b.groups[:1]), ROUTE, shown.append)
    assert len(shown) == 1 and shown[0].startswith("# design.md — Test")
    assert f"Neon on black [ref:{b.short[A]}]" in shown[0] and "deadbeef" not in shown[0]  # cleaned like the final
    assert "## 2. Color palette\n\nPink" in shown[0]


def test_groq_batches_report_progress_between_batches(monkeypatch):
    calls = []

    def fake(settings, task, system, prompt, schema, images=None, route=None, max_tokens=None, on_text=None):
        calls.append(on_text)
        return schema(**{k: f"body of {k}" for k in schema.model_fields})

    monkeypatch.setattr(spec, "structured", fake)
    shown = []
    spec.generate_in_batches(HF, board(), spec.aggregate(board()), Route("groq", "g"), shown.append)
    assert calls == [None] * len(spec.SECTION_BATCHES)  # Groq doesn't stream
    assert len(shown) == len(spec.SECTION_BATCHES) - 1  # the last batch is the finished document
    assert "body of direction" in shown[0] and "body of layout" not in shown[0]


@pytest.mark.parametrize("provider", ["hf", "groq"])
def test_cluster_job_writes_a_cited_brief_from_website_and_artwork(monkeypatch, provider):
    b = board()
    b.focus = spec.Focus(cluster_id="c1", name="Dark Brutalism")
    b.groups = [("Dark Brutalism", [B, C, A])]
    b.refs[A]["note"] = "Bring the letter shapes into the hero."
    b.analyses[A]["observed"] = {"imagery": ["ASCII portrait"], "typography": ["Dense uppercase lettering"]}
    art_cite = f"[ref:{b.short[A]}]"
    page_cite = f"[ref:{b.short[B]}]"
    image = Image.new("RGB", (10, 10))
    saved = {}

    def fake(settings, task, system, prompt, schema, images=None, **kwargs):
        assert task == "spec"
        assert "must add a distinct visual observation or a decision" in system
        assert "only where a specific cited reference or a known task supports them" in system
        if "imagery" in schema.model_fields:
            assert "ASCII portrait" in prompt and "Dense uppercase lettering" in prompt
            assert "Bring the letter shapes into the hero." in prompt
            if provider == "hf":
                assert images == [image]
                assert f"Attached images in order: {art_cite}." in prompt
        bodies = {
            "imagery": f"**Inferred** Build an original two-tone glyph illustration. {art_cite}",
            "typography": f"**Inferred** Use a tightly tracked condensed display face. {page_cite} {art_cite}",
        }
        return schema(**{key: bodies.get(key, "Guidance") for key in schema.model_fields})

    def save(db, user_id, board_id, markdown, kind, sources):
        saved.update(markdown=markdown, kind=kind, sources=sources)

    monkeypatch.setattr(spec, "load_board", lambda *args: b)
    monkeypatch.setattr(spec, "load_images", lambda db, board: [(A, image)])
    monkeypatch.setattr(spec, "spec_routes", lambda settings: [Route(provider, "test")])
    monkeypatch.setattr(spec, "structured", fake)
    monkeypatch.setattr(spec, "save_version", save)
    spec.run_spec_job(replace(HF, hf_images=True), None, "user", b.id, {"cluster_id": "c1"})
    assert saved["kind"] == "generated" and saved["sources"]["cluster_id"] == "c1"
    assert saved["sources"]["cited"] == sorted([A, B])
    assert "Imagery and graphics\n\n**Inferred** Build an original" in saved["markdown"]


def test_a_section_rewrite_streams_into_the_current_document(monkeypatch):
    b = board()
    current = spec.assemble(b, {k: f"old {k}" for k, _, _ in spec.SECTIONS})

    def fake(settings, task, system, prompt, schema, images=None, route=None, max_tokens=None, on_text=None):
        assert "Edit for specificity before returning the brief" in system
        on_text('{"markdown": "new pal')
        return schema(markdown="new palette")

    monkeypatch.setattr(spec, "structured", fake)
    shown = []
    assert spec.regenerate_section(HF, b, current, "palette", ROUTE, shown.append) == "new palette"
    assert "## 2. Color palette\n\nnew pal\n" in shown[0] and "old direction" in shown[0] and "old palette" not in shown[0]


# ---------- partial output on the job row ----------

class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_progress_is_throttled_and_cleared_when_the_job_finishes(tmp_path):
    q = SqliteQueue(tmp_path / "jobs.db", HF)
    q.enqueue("u", "spec", board_id="b")
    job = q.claim()
    w = Worker(HF, db=None, queue=q)
    clock = Clock()
    report = w._progress(job, clock=clock)
    report("one")
    clock.t = 1.0
    report("two")  # within PROGRESS_SECONDS: skipped
    assert q.get(job["id"])["partial"] == "one"
    clock.t = 2.0
    report("three")
    assert q.get(job["id"])["partial"] == "three"
    w._finish(job, {"status": "done"})
    row = q.get(job["id"])
    assert row["status"] == "done" and row["partial"] is None
    q.close()


def test_progress_failure_does_not_fail_the_job_and_finish_skips_partial_when_never_written():
    sent = []

    class Queue:
        def progress(self, job, partial):
            raise RuntimeError("column partial does not exist")

        def finish(self, job, values):
            sent.append(values)

    w = Worker(HF, db=None, queue=Queue())
    job = {"id": "j"}
    w._progress(job)("text")  # logged, not raised
    w._finish(job, {"status": "done"})
    assert sent == [{"status": "done"}]  # works on a database without migration 0010


def test_sqlite_queue_upgrades_a_v1_file(tmp_path):
    path = tmp_path / "jobs.db"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA.replace("  partial      text,\n", ""))
    db.execute("pragma user_version=1")
    db.close()
    q = SqliteQueue(path, HF)
    q.enqueue("u", "spec", board_id="b")
    job = q.claim()
    q.progress(job, "so far")
    assert q.get(job["id"])["partial"] == "so far"
    q.close()


def test_spec_job_passes_progress(monkeypatch):
    got = {}
    monkeypatch.setattr("worker.jobs.run_spec_job", lambda *a, progress=None: got.setdefault("progress", progress))

    class Queue:
        def finish(self, job, values):
            got["values"] = values

    w = Worker(HF, db=None, queue=Queue())
    monkeypatch.setattr(w, "_wait_for_analyses", lambda board_id: None)
    w._run_once({"id": "j", "kind": "spec", "user_id": "u", "board_id": "b", "params": {}, "attempts": 1})
    assert callable(got["progress"]) and got["values"]["status"] == "done"
