import json

import pytest

from src import normalise as N


def test_extract_html_strips_fences_and_chatter():
    assert N.extract_html("```html\n<!doctype html><html><body>x</body></html>\n```") == "<!doctype html><html><body>x</body></html>\n"
    assert N.extract_html("Sure!\n<!DOCTYPE html>\n<html></html>\nHope it helps") == "<!DOCTYPE html>\n<html></html>\n"
    assert N.extract_html("no document here") is None


def test_cache_key_depends_on_page_and_prompt(monkeypatch):
    a, b = N.cache_key("<p>a</p>"), N.cache_key("<p>b</p>")
    assert a != b and a == N.cache_key("<p>a</p>")
    monkeypatch.setattr(N, "PROMPT_VERSION", "v999")
    assert N.cache_key("<p>a</p>") != a


def test_child_env_never_passes_api_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "y")
    env = N.child_env()
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env


@pytest.mark.parametrize("html,n", [
    ('<img src="https://x.com/a.png">', 1), ('<link rel="stylesheet" href="a.css">', 1),
    ("<style>@import 'x.css'; div{background:url(//cdn.x/a.png)}</style>", 2),
    ('<a href="#">ok</a><img src="data:image/png;base64,AA">', 0),
])
def test_external_refs(html, n):
    assert len(N.EXTERNAL_RE.findall(html)) == n


def fake_result(text="<!doctype html><html><body><h1>X</h1></body></html>"):
    return {"result": text, "is_error": False, "total_cost_usd": 0.05,
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 5000,
                      "output_tokens": 3000, "output_tokens_details": {"thinking_tokens": 200}},
            "modelUsage": {"claude-sonnet-5-5": {}}}


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    for name in ("TIERA", "TIERB", "CACHE"):
        (tmp_path / name).mkdir()
        monkeypatch.setattr(N, name, tmp_path / name)
    monkeypatch.setattr(N, "COST_LOG", tmp_path / "cost.log")
    (tmp_path / "TIERA" / "site.com.html").write_text("<html><body>real page</body></html>", encoding="utf-8")
    return tmp_path


def test_normalise_one_calls_once_then_uses_cache(dirs, monkeypatch):
    calls = []
    monkeypatch.setattr(N, "call_claude", lambda html: calls.append(html) or fake_result())
    first = N.normalise_one("site.com", "claude")
    second = N.normalise_one("site.com", "claude")
    assert len(calls) == 1
    assert first["status"] == "ok" and not first["from_cache"] and second["from_cache"]
    assert (dirs / "TIERB" / "site.com.html").read_text(encoding="utf-8").startswith("<!doctype html>")
    log = [json.loads(l) for l in (dirs / "cost.log").read_text().splitlines()]
    assert len(log) == 1 and log[0]["input_tokens"] == 5010 and log[0]["output_tokens"] == 3000
    assert N.spent_usd() == pytest.approx(0.05)


def test_normalise_one_no_html(dirs, monkeypatch):
    monkeypatch.setattr(N, "call_claude", lambda html: fake_result("I can't do that."))
    assert N.normalise_one("site.com", "claude")["status"] == "no_html"


def test_usage_limit_is_recognised():
    for msg in ("Claude AI usage limit reached|1734200000", "You've hit your limit · resets 5pm"):
        assert N.LIMIT_RE.search(msg)
    assert not N.LIMIT_RE.search("<!doctype html><p>Speed limit 30</p>")


def oc_lines(*events):
    return "\n".join(json.dumps(e) for e in events)


def test_parse_opencode_events():
    out = N.parse_opencode_events(oc_lines(
        {"type": "step_start", "part": {}},
        {"type": "text", "part": {"text": "<!doctype html><html>"}},
        {"type": "text", "part": {"text": "</html>"}},
        {"type": "step_finish", "part": {"cost": 0, "tokens": {"input": 3000, "output": 1400, "reasoning": 13000, "cache": {"read": 12800}}}}))
    assert out["result"] == "<!doctype html><html></html>" and out["tool_calls"] == 0
    assert out["usage"]["output_tokens"] == 14400 and out["usage"]["output_tokens_details"]["thinking_tokens"] == 13000
    assert out["usage"]["input_tokens"] + out["usage"]["cache_read_input_tokens"] == 15800


def test_parse_opencode_free_limit_stops_the_run():
    with pytest.raises(N.UsageLimitHit):
        N.parse_opencode_events(oc_lines({"type": "error", "error": {"message": "Free usage limit reached. Connect a provider"}}))
    with pytest.raises(RuntimeError):
        N.parse_opencode_events(oc_lines({"type": "error", "error": {"message": "model not found"}}))


def test_backends_cache_separately(dirs, monkeypatch):
    monkeypatch.setattr(N, "call_claude", lambda html: fake_result())
    monkeypatch.setattr(N, "call_opencode", lambda html, d: {**fake_result(), "modelUsage": {N.OPENCODE_MODEL: {}}})
    a = N.normalise_one("site.com", "claude")
    b = N.normalise_one("site.com", "opencode")
    assert a["cache_key"] != b["cache_key"] and not b["from_cache"] and b["model"] == N.OPENCODE_MODEL


def test_import_written(dirs, monkeypatch, tmp_path):
    from src import common
    monkeypatch.setattr(N, "State", lambda: common.State(tmp_path / "state.sqlite"))
    monkeypatch.setattr(N, "DATA", tmp_path)
    (dirs / "TIERB" / "site.com.html").write_text("Here you go:\n<!doctype html><html></html>", encoding="utf-8")
    assert N.import_written("freebuff") == 1
    assert (dirs / "TIERB" / "site.com.html").read_text(encoding="utf-8").startswith("<!doctype html>")
    assert N.import_written("freebuff") == 0


def test_codex_backend_caches_separately(dirs, monkeypatch):
    monkeypatch.setattr(N, "call_codex", lambda html, d: {**fake_result(), "modelUsage": {N.CODEX_MODEL: {}}})
    monkeypatch.setattr(N, "call_claude", lambda html: fake_result())
    a = N.normalise_one("site.com", "codex")
    b = N.normalise_one("site.com", "claude")
    assert a["model"] == N.CODEX_MODEL and a["cache_key"] != b["cache_key"]
