"""hf-check (COLOR_FONT_TOOLS.md §19) and compare-models (§18.9) against a mock endpoint / local store."""

import base64
import dataclasses
import io
import json

import httpx
import pytest
from PIL import Image

from worker import hf_rollout, llm, metrics, spec
from worker.config import Settings
from worker.localdb import LOCAL_USER, LocalDB
from worker.store import LocalStore
from worker.sync import SyncService

from test_local_pipeline import BASE

GOOD = ("---\nname: Smoke test\nwebsite: https://example.com\ndesign_language: dark-tech\ndescription: x\n"
        "colors:\n  canvas: \"#0b0b0f\"\n  surface: \"#15151c\"\n  ink: \"#f4f4f5\"\n  cta: \"#ff4d2e\"\n"
        "typography: {}\nrounded: {}\nspacing: {}\n---\n\n"
        + "".join(f"## {s}\n\nText.\n\n" for s in hf_rollout.SECTIONS))
HF = dict(llm_provider="hf", hf_base_url="https://hf.test/v1", hf_api_key="jcg_x", hf_model="justcreate",
          hf_warmup_seconds=0)


@pytest.fixture
def endpoint(monkeypatch):
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if body["max_tokens"] == 1:  # the warm-up ping
            return httpx.Response(200, json={"choices": [{"message": {"content": "p"}, "finish_reason": "length"}]})
        if body.get("response_format"):
            content = json.dumps({k: "Body [ref:a1b2c3]." for k in spec.SpecSections.model_fields})
        else:
            content = GOOD
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 900, "completion_tokens": 1800}})

    monkeypatch.setattr(llm, "_hf_client", httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(llm, "_hf_schema_mode", None)
    return seen


def test_doc_checks():
    c = hf_rollout.doc_checks(GOOD)
    assert c == {"front_matter_valid": True, "sections_complete": True, "design_language_ok": True, "repeat_lines": 0.0}
    assert not hf_rollout.doc_checks("## Overview\n")["front_matter_valid"]


def test_hf_check_passes_on_a_good_endpoint(endpoint):
    lines = []
    settings = dataclasses.replace(BASE, **HF)
    assert hf_rollout.check(settings, out=lines.append)
    assert any(line.startswith("ok   design") for line in lines)
    assert any(line.startswith("ok   spec JSON") for line in lines)
    design_call = next(b for b in endpoint if b["max_tokens"] == settings.hf_max_tokens and not b.get("response_format"))
    assert design_call["chat_template_kwargs"] == {"enable_thinking": False}
    assert design_call["messages"][0]["content"][1]["text"].startswith("You are given a website screenshot")


def test_hf_check_fails_without_an_endpoint():
    lines = []
    assert not hf_rollout.check(dataclasses.replace(BASE, llm_provider="hf"), out=lines.append)
    assert "NOT SET" in lines[0]


def test_compare_writes_both_sides(tmp_path, monkeypatch):
    settings: Settings = dataclasses.replace(BASE, **HF, groq_api_key="gsk_x", local_home=str(tmp_path / "home"),
                                             measure_fonts=False)
    store = LocalStore(tmp_path / "home")
    db = LocalDB(store)
    sync = SyncService(store, settings)
    for n, color in enumerate(("white", "black")):
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), color).save(buf, format="PNG")
        cap = {"type": "capture", "id": f"c{n}", "image": {"data": base64.b64encode(buf.getvalue()).decode()},
               "page_url": f"https://site{n}.com/", "page_title": f"Site {n}"}
        image_id = sync.handle(cap)["image_id"]
        db.insert("analyses", {"reference_id": image_id, "user_id": LOCAL_USER, "observed": {}})

    def fake(settings, route, image, measured, context):
        if route.provider == "groq" and context["title"] == "Site 1":
            raise RuntimeError("quota")
        return GOOD.replace("Smoke test", f"{context['title']} by {route.provider}")

    monkeypatch.setattr(hf_rollout, "_design_with", fake)
    out = tmp_path / "out"
    summary = hf_rollout.compare(settings, db, LOCAL_USER, images=5, clusters=0, out_dir=out, log=lambda *_: None)
    store.close()
    assert summary["hf"]["n"] == 2 and summary["hf"]["failed"] == 0 and summary["hf"]["sections_complete_%"] == 100.0
    assert summary["groq"]["failed"] == 1
    page = (out / "compare.html").read_text(encoding="utf-8")
    assert "Site 0 by hf" in page and "Site 0 by groq" in page and "quota" in page
    assert json.loads((out / "results.json").read_text(encoding="utf-8"))["sides"]["hf"] == "justcreate"


def test_metrics_count_fallbacks_and_rate():
    metrics.reset()
    with metrics.llm_call("hf", "m", "spec"):
        pass
    metrics.fallback("spec", "hf", "503")
    snap = metrics.snapshot()
    assert snap["fallbacks"] == {"spec": 1} and snap["fallback_rate"] == 1.0
