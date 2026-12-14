from dataclasses import replace

from worker.config import Settings
from worker.llm import model_for, prompt_budget, strict_schema
from worker.spec import reference_lines
from worker.vision import ReferenceAnalysis

from test_spec import A, B, C, board

BASE = Settings(
    supabase_url="https://x.supabase.co", supabase_secret_key="k", anthropic_api_key=None, gemini_api_key=None,
    groq_api_key=None, llm_provider=None, analysis_model="claude-haiku-5-5", naming_model="claude-sonnet-5-5",
    gemini_model="gemini-lite", gemini_naming_model="gemini-flash", groq_vision_model="qwen/q", groq_text_model="openai/gpt-oss",
    clip_model="ViT-B-32", clip_pretrained="x", poll_seconds=5, max_attempts=5,
)


def test_provider_order_and_override():
    assert BASE.provider is None and BASE.analysis_model_name == "heuristic-v1"
    both = replace(BASE, gemini_api_key="g", groq_api_key="q")
    assert both.provider == "groq"  # Claude > Groq > Gemini by default
    assert replace(both, llm_provider="gemini").provider == "gemini"
    assert replace(BASE, gemini_api_key="g", llm_provider="groq").provider == "gemini"  # override needs its key


def test_groq_models_by_task():
    groq = replace(BASE, groq_api_key="q")
    assert model_for(groq, "analysis") == "qwen/q"  # needs vision
    assert model_for(groq, "spec") == model_for(groq, "naming") == "openai/gpt-oss"
    assert prompt_budget(groq) < prompt_budget(replace(BASE, gemini_api_key="g"))


def test_strict_schema_inlines_and_requires_everything():
    s = strict_schema(ReferenceAnalysis)
    assert "$defs" not in str(s) and "$ref" not in str(s)
    assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])
    observed = s["properties"]["observed"]
    assert observed["type"] == "object" and observed["additionalProperties"] is False
    assert set(observed["required"]) == set(observed["properties"])


def test_reference_lines_respect_budget_and_put_cluster_members_first():
    b = board()
    full = reference_lines(b)
    assert full.count("[ref:") == 3
    first = full.splitlines()[0]
    assert b.short[A] in first  # first member of the first group comes first
    tight = reference_lines(b, budget=len(first) + 5)
    assert tight.count("[ref:") == 1 and "+2 more references" in tight
    assert {b.short[B], b.short[C]}.isdisjoint(set(tight.split("[ref:")[1:2]))


# ---------- HF provider (mock endpoint: no key or network needed) ----------

import json

import httpx
import pytest
from pydantic import BaseModel

from worker import llm, spec
from worker.llm import Route, routes, structured

HF = replace(BASE, groq_api_key="q", llm_provider="hf", hf_base_url="https://hf.test/v1", hf_api_key="hf_x", hf_model="jc/qwen-ft")


class Names(BaseModel):
    name: str
    summary: str


@pytest.fixture
def endpoint(monkeypatch):
    """Mock chat-completions endpoint: `replies` is a queue of (status, content | body); requests are recorded."""
    state = {"replies": [], "requests": []}

    def handle(request: httpx.Request) -> httpx.Response:
        state["requests"].append(json.loads(request.content))
        status, payload = state["replies"].pop(0)
        if status >= 400:
            return httpx.Response(status, text=payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": payload}, "finish_reason": "stop"}]})

    monkeypatch.setattr(llm, "_hf_client", httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(llm, "_hf_schema_mode", None)
    return state


def test_hf_routing_keeps_analysis_on_current_provider():
    assert HF.provider == "groq" and HF.provider_for("analysis") == "groq"
    assert HF.provider_for("spec") == HF.provider_for("naming") == "hf"
    assert routes(HF, "spec") == [Route("hf", "jc/qwen-ft"), Route("groq", "openai/gpt-oss")]
    assert routes(HF, "analysis") == [Route("groq", "qwen/q")]
    assert llm.prompt_budget(HF) == 60_000  # large budget for hf…
    assert llm.prompt_budget(HF, "groq") == 9_000  # …small when the Groq fallback runs
    assert [r.provider for r in spec.spec_routes(HF)] == ["hf", "groq", "groq"]


def test_hf_needs_all_three_values_else_falls_back():
    for missing in ("hf_base_url", "hf_api_key", "hf_model"):
        partial = replace(HF, **{missing: None})
        assert partial.provider_for("spec") == "groq" and routes(partial, "spec") == [Route("groq", "openai/gpt-oss")]
    only_hf = replace(HF, groq_api_key=None)
    assert only_hf.provider is None and routes(only_hf, "naming") == [Route("hf", "jc/qwen-ft")]
    assert routes(only_hf, "analysis") == []


def test_hf_json_schema_mode(endpoint):
    endpoint["replies"] = [(200, '{"name": "Swiss", "summary": "grids"}')]
    out = structured(HF, "naming", "sys", "hello", Names)
    assert out == Names(name="Swiss", summary="grids")
    req = endpoint["requests"][0]
    assert req["model"] == "jc/qwen-ft" and req["response_format"]["type"] == "json_schema"
    assert req["response_format"]["json_schema"]["schema"]["additionalProperties"] is False
    assert req["messages"][0] == {"role": "system", "content": "sys"}


def test_hf_falls_back_to_prompted_schema_when_unsupported(endpoint):
    endpoint["replies"] = [
        (422, '{"error":"response_format json_schema is not supported"}'),
        (200, '<think>hmm</think>\n```json\n{"name": "Brutal", "summary": "raw"}\n```'),
        (200, '{"name": "Second", "summary": "call"}'),
    ]
    assert structured(HF, "naming", "sys", "hi", Names).name == "Brutal"  # think + fence stripped
    prompted = endpoint["requests"][1]
    assert "response_format" not in prompted and "JSON schema" in prompted["messages"][0]["content"]
    structured(HF, "naming", "sys", "hi", Names)  # remembered: no schema mode attempt again
    assert len(endpoint["requests"]) == 3 and "response_format" not in endpoint["requests"][2]


def test_hf_retries_once_on_bad_json_then_gives_up(endpoint):
    endpoint["replies"] = [(200, "not json"), (200, '{"name": "Ok", "summary": "s"}')]
    assert structured(HF, "naming", "sys", "hi", Names, route=Route("hf", "jc/qwen-ft")).name == "Ok"
    endpoint["replies"] = [(200, "nope"), (200, '{"name": 1}')]
    with pytest.raises(RuntimeError, match="no valid JSON"):
        structured(HF, "naming", "sys", "hi", Names, route=Route("hf", "jc/qwen-ft"))
    assert len(endpoint["requests"]) == 4  # exactly one retry each time


def test_hf_error_falls_back_to_current_provider(endpoint, monkeypatch):
    endpoint["replies"] = [(503, "Service Unavailable: scaled to zero")]
    calls = []

    def fake_groq(settings, model, task, system, text, schema, jpegs, max_tokens=None):
        calls.append(model)
        return Names(name="From Groq", summary="fallback")

    monkeypatch.setattr(llm, "_groq", fake_groq)
    once = replace(HF, llm_max_retries=0)  # retries are test_reliability's; here only the fallback
    assert structured(once, "spec", "sys", "hi", Names).name == "From Groq"
    assert calls == ["openai/gpt-oss"]
    # An explicit route is one call: the caller (spec._with_fallback) owns the chain.
    endpoint["replies"] = [(429, "rate limited")]
    with pytest.raises(llm.HFError, match="429"):
        structured(once, "spec", "sys", "hi", Names, route=Route("hf", "jc/qwen-ft"))
    assert spec.failure_reason(["HF endpoint error 429: rate limited"]).startswith("the AI provider is rate-limiting")


def test_hf_sends_images_only_when_enabled(endpoint):
    from PIL import Image

    img = Image.new("RGB", (40, 40), "red")
    endpoint["replies"] = [(200, '{"name": "a", "summary": "b"}')] * 2
    structured(HF, "spec", "sys", "hi", Names, images=[img])
    assert endpoint["requests"][0]["messages"][1]["content"] == "hi"
    structured(replace(HF, hf_images=True), "spec", "sys", "hi", Names, images=[img])
    parts = endpoint["requests"][1]["messages"][1]["content"]
    assert parts[0]["type"] == "image_url" and parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_spec_fallback_chain_tries_hf_first_then_current_provider():
    tried = []

    def call(route):
        tried.append(route)
        if route.provider == "hf":
            raise llm.HFError(503, "loading")
        return "doc"

    result, model, reason, fallback_from = spec._with_fallback(HF, call)
    assert (result, model, reason, fallback_from) == ("doc", "openai/gpt-oss", None, "hf")
    assert [r.provider for r in tried] == ["hf", "groq"]
    assert spec._with_fallback(replace(HF, groq_api_key=None, hf_model=None), call) == (None, None, "no AI model is configured", None)
