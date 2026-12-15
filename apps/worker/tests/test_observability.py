"""Phase 9: keychain secrets, settings file, HTTPS-only endpoints, redacted JSON logs with request ids,
metrics, crash reports, and the desktop app's settings / metrics / logs page."""

import dataclasses
import json
import logging
import sys
import threading
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel

from worker import config, crash, keychain, llm, logs, metrics, reliability
from worker.config import Settings

BASE = Settings(
    supabase_url="https://x.supabase.co", supabase_secret_key="k", anthropic_api_key=None, gemini_api_key=None,
    groq_api_key=None, llm_provider=None, analysis_model="a", naming_model="n", gemini_model="g",
    gemini_naming_model="gn", groq_vision_model="qwen/q", groq_text_model="openai/gpt-oss", clip_model="ViT-B-32",
    clip_pretrained="x", poll_seconds=5, max_attempts=5,
)
HF = replace(BASE, llm_provider="hf", hf_base_url="https://hf.test/v1", hf_api_key="hf_secretvalue123", hf_model="jc/ft")


class Names(BaseModel):
    name: str


# ---------- keychain ----------

def test_keychain_round_trip_and_hint():
    keychain.set_secret("GROQ_API_KEY", "  gsk_abcdefghijklmnop  ")
    assert keychain.get_secret("GROQ_API_KEY") == "gsk_abcdefghijklmnop"
    assert keychain.secrets() == {"GROQ_API_KEY": "gsk_abcdefghijklmnop"}
    assert keychain.hint("gsk_abcdefghijklmnop") == "…mnop" and keychain.hint("short") == "set"
    keychain.set_secret("GROQ_API_KEY", "")  # empty = remove
    assert keychain.get_secret("GROQ_API_KEY") is None
    keychain.delete_secret("GROQ_API_KEY")  # already gone: no error
    with pytest.raises(ValueError):
        keychain.set_secret("SUPABASE_SECRET_KEY", "x")


def test_no_keychain_reads_empty_and_refuses_writes(monkeypatch):
    def unavailable():
        raise keychain.KeychainUnavailable("no OS keychain")

    monkeypatch.setattr(keychain, "_keyring", unavailable)
    assert keychain.get_secret("HF_API_KEY") is None and keychain.secrets() == {}
    with pytest.raises(keychain.KeychainUnavailable):
        keychain.set_secret("HF_API_KEY", "jcg_token")


# ---------- settings ----------

def test_desktop_settings_come_from_settings_json_and_keychain(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path / "no-repo")  # no .env files
    for name in ("LLM_PROVIDER", "HF_BASE_URL", "HF_MODEL", "HF_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY",
                 "GEMINI_API_KEY", "GOOGLE_API_KEY", "CRASH_REPORTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JUSTCREATE_HOME", str(tmp_path))
    config.save_settings(tmp_path, {"LLM_PROVIDER": "hf", "HF_BASE_URL": "https://gw.test/v1", "HF_MODEL": "m",
                                    "CRASH_REPORTS": "1"})
    keychain.set_secret("HF_API_KEY", "jcg_fromkeychain123")
    keychain.set_secret("GROQ_API_KEY", "gsk_fromkeychain123")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_fromshell12345")  # the shell wins over the keychain

    s = config.load_settings(require_supabase=False, desktop=True)
    assert (s.llm_provider, s.hf_base_url, s.hf_model, s.hf_api_key) == ("hf", "https://gw.test/v1", "m", "jcg_fromkeychain123")
    assert s.groq_api_key == "gsk_fromshell12345" and s.crash_reports and s.provider_for("spec") == "hf"
    # The online worker / CLI (desktop=False) reads neither.
    plain = config.load_settings(require_supabase=False)
    assert plain.hf_api_key is None and plain.llm_provider is None
    # Keys never go into settings.json, and unknown names are refused.
    with pytest.raises(ValueError):
        config.save_settings(tmp_path, {"HF_API_KEY": "jcg_x"})
    config.save_settings(tmp_path, {"CRASH_REPORTS": None})
    assert "CRASH_REPORTS" not in json.loads((tmp_path / "settings.json").read_text())


def test_hf_endpoint_must_be_https_except_loopback():
    assert config.secure_url("https://gw.test/v1")
    assert config.secure_url("http://127.0.0.1:9000/v1") and config.secure_url("http://localhost/v1")
    assert not config.secure_url("http://gw.test/v1") and not config.secure_url("ftp://x") and not config.secure_url(None)
    for invalid in ("https://", "https://[broken", "https://test:bad/v1", "https://me:pass@host.test/v1",
                    "https://host.test/v1?token=secret", "https://host.test/v1#fragment"):
        assert not config.secure_url(invalid)
    assert HF.hf_ready
    plain_http = replace(HF, hf_base_url="http://gw.test/v1", groq_api_key="q")
    assert not plain_http.hf_ready and plain_http.provider_for("spec") == "groq"  # key never sent in the clear


# ---------- logs ----------

def test_redaction_of_keys_tokens_and_image_data():
    logs.add_secret("custom-secret-value-42")
    text = ("key sk-ant-api03-abcdefghijkl gsk_ABCDEFGH12345678 hf_abcdefghijklmnop jcg_tok-en_123456789 "
            "AIzaSyA1234567890abcdefghijklmnopqrstu Authorization: Bearer abc.def.ghi123 "
            "img data:image/png;base64,iVBORw0KGgoAAAANSUhEUg== api_key=\"zzzzzzzzzz\" custom-secret-value-42 "
            + "A" * 300)
    out = logs.redact(text)
    for leaked in ("sk-ant-api03", "gsk_ABCDEFGH", "hf_abcdefghij", "jcg_tok", "AIzaSyA", "abc.def.ghi123",
                   "iVBORw0KGgo", "zzzzzzzzzz", "custom-secret-value-42", "A" * 300):
        assert leaked not in out, leaked
    assert "[data url]" in out and "[base64]" in out
    assert logs.redact("input_tokens=1234 max_tokens: 8192 job 9f8e") == "input_tokens=1234 max_tokens: 8192 job 9f8e"


def _capture(formatter: logging.Formatter) -> tuple[logging.Logger, list[str]]:
    lines: list[str] = []

    class ListHandler(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    handler = ListHandler()
    handler.setFormatter(formatter)
    handler.addFilter(logs.RedactFilter())
    logger = logging.getLogger(f"test.{id(lines)}")
    logger.propagate = False
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return logger, lines


def test_json_lines_carry_request_id_fields_and_redacted_tracebacks():
    logger, lines = _capture(logs.JsonFormatter())
    with logs.request("job-123"):
        logger.info("calling with %s", "Bearer sekrit-token-value")
        try:
            raise RuntimeError("failed with key gsk_ABCDEFGH12345678")
        except RuntimeError:
            logger.exception("boom")
    logger.info("llm call", extra={"fields": {"provider": "hf", "ms": 12}})
    first, second, third = (json.loads(line) for line in lines)
    assert first["request_id"] == "job-123" and first["level"] == "info" and "sekrit" not in first["msg"]
    assert second["request_id"] == "job-123" and "RuntimeError" in second["exc"] and "gsk_ABCD" not in second["exc"]
    assert "request_id" not in third and third["provider"] == "hf" and third["ms"] == 12


def test_text_console_format_shows_request_id():
    logger, lines = _capture(logs.TextFormatter())
    with logs.request("abc"):
        logger.warning("slow")
    assert lines[0].endswith("[abc]: slow")


def test_log_reader_filters_and_reads_rotated_files(tmp_path):
    path = tmp_path / "app.log"
    rows = lambda *entries: "\n".join(json.dumps(e) for e in entries) + "\n"  # noqa: E731
    (tmp_path / "app.log.1").write_text(rows({"ts": "1", "level": "error", "msg": "old error", "request_id": "j1"}) +
                                        "a plain text line from an older version\n")
    path.write_text(rows({"ts": "2", "level": "info", "msg": "started"},
                         {"ts": "3", "level": "warning", "msg": "slow call", "request_id": "j1"},
                         {"ts": "4", "level": "debug", "msg": "noise"}))
    assert [e["msg"] for e in logs.read(path)] == ["old error", "a plain text line from an older version", "started",
                                                     "slow call"]
    assert [e["msg"] for e in logs.read(path, level="warning")] == ["old error", "slow call"]
    assert [e["msg"] for e in logs.read(path, request_id="j1")] == ["old error", "slow call"]
    assert [e["msg"] for e in logs.read(path, search="SLOW")] == ["slow call"]
    assert [e["msg"] for e in logs.read(path, limit=1)] == ["slow call"]
    assert logs.read(tmp_path / "missing.log") == []


def test_setup_writes_redacted_json_file(tmp_path):
    root = logging.getLogger()
    before = list(root.handlers), root.level
    try:
        logs.setup(file=tmp_path / "logs" / "app.log", console=False)
        with logs.request("r1"):
            logging.getLogger("worker.test").info("key=%s", "hf_abcdefghijklmnop")
        for handler in root.handlers:
            handler.flush()
        entry = json.loads((tmp_path / "logs" / "app.log").read_text().splitlines()[-1])
        assert entry["request_id"] == "r1" and "hf_abcdef" not in entry["msg"]
    finally:
        for handler in list(root.handlers):
            if getattr(handler, "_justcreate", False):
                root.removeHandler(handler)
                handler.close()
        for handler in before[0]:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(before[1])


# ---------- metrics ----------

@pytest.fixture
def endpoint(monkeypatch):
    state = {"replies": []}

    def handle(request: httpx.Request) -> httpx.Response:
        kind, payload = state["replies"].pop(0)
        if kind == "sse":
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="".join(f"{line}\n" for line in payload).encode())
        if isinstance(kind, int) and kind >= 400:
            return httpx.Response(kind, text=payload)
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(llm, "_hf_client", httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(llm, "_hf_schema_mode", None)
    return state


def reply(content: str, usage: dict | None = None) -> dict:
    body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
    return {**body, "usage": usage} if usage else body


def test_llm_call_metrics_with_reported_usage_retries_and_sink(endpoint):
    seen = []
    metrics.add_sink(seen.append)
    endpoint["replies"] = [(503, "loading"), (200, reply('{"name": "Swiss"}', {"prompt_tokens": 120, "completion_tokens": 8}))]
    assert llm.structured(HF, "naming", "sys", "hello", Names) == Names(name="Swiss")
    snap = metrics.snapshot()["llm"]["hf"]
    assert snap["calls"] == 1 and snap["errors"] == 0 and snap["retries"] == 1
    assert (snap["input_tokens"], snap["output_tokens"]) == (120, 8) and not snap["estimated_tokens"]
    assert snap["latency_ms_p50"] is not None and snap["ttft_ms_p50"] is None  # not streamed
    assert len(seen) == 1 and seen[0].task == "naming" and seen[0].model == "jc/ft"


def test_tokens_estimated_when_endpoint_reports_none_and_errors_counted(endpoint):
    endpoint["replies"] = [(200, reply('{"name": "Bold"}'))]
    llm.structured(HF, "naming", "s" * 400, "t" * 400, Names)
    endpoint["replies"] = [(400, "bad request")]
    with pytest.raises(Exception):
        llm.structured(HF, "naming", "sys", "other", Names)
    snap = metrics.snapshot()["llm"]["hf"]
    assert snap["calls"] == 2 and snap["errors"] == 1 and snap["error_rate"] == 0.5
    assert snap["estimated_tokens"] and snap["input_tokens"] >= 200 and snap["output_tokens"] >= 1


def test_streamed_call_records_ttft_and_stream_usage(endpoint):
    chunks = ['{"name": ', '"Grid"}']
    lines = []
    for n, delta in enumerate(chunks):
        lines += [f"data: {json.dumps({'choices': [{'delta': {'content': delta}, 'finish_reason': 'stop' if n else None}]})}", ""]
    lines += [f"data: {json.dumps({'choices': [], 'usage': {'prompt_tokens': 50, 'completion_tokens': 4}})}", "",
              "data: [DONE]", ""]
    endpoint["replies"] = [("sse", lines)]
    llm.structured(HF, "spec", "sys", "hello", Names, on_text=lambda text: None)
    snap = metrics.snapshot()["llm"]["hf"]
    assert snap["ttft_ms_p50"] is not None and (snap["input_tokens"], snap["output_tokens"]) == (50, 4)


def test_cache_hits_are_reported(endpoint, tmp_path):
    from worker import cache

    cache.reset()
    cached = replace(HF, llm_cache_path=str(tmp_path / "cache.db"))
    endpoint["replies"] = [(200, reply('{"name": "Swiss"}'))]
    llm.structured(cached, "naming", "sys", "same", Names)
    llm.structured(cached, "naming", "sys", "same", Names)  # from the cache: no request, no call recorded
    snap = metrics.snapshot()
    assert snap["cache"] == {"hits": 1, "misses": 1, "hit_rate": 0.5} and snap["llm"]["hf"]["calls"] == 1
    cache.reset()


def test_percentiles_tokens_per_sec_and_jobs(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(metrics, "_clock", lambda: now[0])
    for seconds in (1, 2, 3, 4, 10):
        with metrics.llm_call("groq", "m", "analysis"):
            now[0] += 0.5
            metrics.first_token()
            now[0] += seconds - 0.5
            metrics.usage(100, 50)
    snap = metrics.snapshot()["llm"]["groq"]
    assert snap["latency_ms_p50"] == 3000 and snap["latency_ms_p95"] == 10000 and snap["ttft_ms_p50"] == 500
    assert snap["tokens_per_sec_p50"] == round(50 / 2.5, 1)
    metrics.job_done("spec", True, 30.0)
    metrics.job_done("spec", False, 2.0)
    jobs = metrics.snapshot()["jobs"]["spec"]
    assert jobs == {"done": 1, "failed": 1, "error_rate": 0.5, "seconds_p50": 30.0, "seconds_p95": 30.0}
    assert metrics.percentile([], 50) is None


def test_reliability_counts_retries_into_the_current_call():
    attempts = iter([httpx.ConnectTimeout("slow"), httpx.ConnectTimeout("slow"), "ok"])

    def flaky():
        value = next(attempts)
        if isinstance(value, Exception):
            raise value
        return value

    with metrics.llm_call("gemini", "g", "analysis") as record:
        assert reliability.call(BASE, "gemini", flaky) == "ok"
    assert record.retries == 2 and record.ok


# ---------- crash reports ----------

def _raise(message: str):
    secret_local = "prompt text that must not leak"  # noqa: F841 - locals must not be in the report
    raise ValueError(message)


def test_crash_report_has_stack_but_no_locals_or_keys():
    try:
        _raise("failed calling with Bearer abcdefghijklmnop")
    except ValueError:
        entry = crash.report(*sys.exc_info(), thread="main")
    text = json.dumps(entry)
    assert entry["type"] == "ValueError" and entry["stack"][-1]["function"] == "_raise"
    assert entry["stack"][-1]["file"] == "test_observability.py"  # file name only, no user paths
    assert "abcdefghijklmnop" not in text and "prompt text" not in text


def test_crash_upload_only_when_opted_in_and_https(tmp_path):
    folder = tmp_path / "crashes"
    for n in range(3):
        crash.save(folder, {**crash.report(ValueError, ValueError("x"), None), "id": str(n) * 32})
    received = []

    def handle(request):
        received.append(json.loads(request.content))
        return httpx.Response(202 if len(received) < 3 else 503)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    assert crash.upload(folder, "https://crash.test/r", enabled=False, client=client) == 0
    assert crash.upload(folder, "http://crash.test/r", enabled=True, client=client) == 0  # not https
    assert received == []
    assert crash.upload(folder, "https://crash.test/r", enabled=True, client=client) == 2
    assert len(crash.pending(folder)) == 1  # the 503 one stays for next time


def test_crash_save_keeps_the_newest_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(crash, "KEEP", 2)
    for n in range(4):
        crash.save(tmp_path, {"time": f"2026-12-12T00:00:0{n}Z", "id": str(n) * 32})
    assert [p.name[:17] for p in crash.pending(tmp_path)] == ["2026-12-12T000002", "2026-12-12T000003"]


def test_uncaught_thread_exception_is_written(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    crash.install(tmp_path)
    thread = threading.Thread(target=_raise, args=("thread died",), name="runner-1")
    thread.start()
    thread.join()
    reports = crash.pending(tmp_path / "crashes")
    assert len(reports) == 1
    entry = json.loads(reports[0].read_text())
    assert entry["thread"] == "runner-1" and entry["message"] == "thread died"


# ---------- the desktop app's page ----------

@pytest.fixture
def ui_app(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from worker import ui
    from worker.store import LocalStore

    monkeypatch.setattr(config, "ROOT", tmp_path / "no-repo")
    for name in ("LLM_PROVIDER", "HF_BASE_URL", "HF_MODEL", "HF_API_KEY", "CRASH_REPORTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JUSTCREATE_HOME", str(tmp_path))
    gateway_calls = []

    def gateway(request: httpx.Request) -> httpx.Response:
        gateway_calls.append((request.url.path, dict(request.headers), request.content))
        if request.url.path == "/v1/auth/login":
            body = json.loads(request.content)
            if body["password"] != "right":
                return httpx.Response(401, json={"error": {"message": "Wrong email or password."}})
            return httpx.Response(200, json={"token": "jcg_newtoken1234567", "user": {"id": "u1"}})
        return httpx.Response(200, json={"ok": True})

    store = LocalStore(tmp_path)
    reloads = []
    app = FastAPI()
    ui.mount(app, home=tmp_path, token="app-token", store=store, reload=lambda: reloads.append(1),
             http=httpx.Client(transport=httpx.MockTransport(gateway)))
    client = TestClient(app, base_url="http://127.0.0.1:5555")
    yield client, tmp_path, gateway_calls, store, reloads
    store.close()


def sign_in(client) -> None:
    path = client.post("/ui/session", headers={"X-JustCreate-Sync": "app-token"}).json()["path"]
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 303 and "httponly" in response.headers["set-cookie"].lower()
    assert "samesite=strict" in response.headers["set-cookie"].lower()


UI = {"X-JustCreate-UI": "1"}


def test_page_needs_the_app_token_then_a_one_time_code(ui_app):
    client, *_ = ui_app
    assert client.post("/ui/session").status_code == 403
    assert client.post("/ui/session", headers={"X-JustCreate-Sync": "wrong"}).status_code == 403
    assert client.get("/ui/").status_code == 401
    assert client.get("/ui/api/state", headers=UI).status_code == 401
    path = client.post("/ui/session", headers={"X-JustCreate-Sync": "app-token"}).json()["path"]
    assert client.get(path, follow_redirects=False).status_code == 303
    assert client.get(path, follow_redirects=False).status_code == 403  # used once only
    page = client.get("/ui/")
    assert page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"]
    assert client.get("/ui/app.js").status_code == 200 and client.get("/ui/settings.json").status_code == 404


def test_codes_expire():
    from worker import ui

    now = [0.0]
    sessions = ui.Sessions(clock=lambda: now[0])
    code = sessions.code()
    now[0] += ui.CODE_SECONDS + 1
    assert sessions.redeem(code) is None and not sessions.valid("anything") and not sessions.valid(None)


def test_api_refuses_other_hosts_missing_header_and_cross_site(ui_app):
    client, *_ = ui_app
    sign_in(client)
    assert client.get("/ui/api/state", headers=UI).status_code == 200
    assert client.get("/ui/api/state").status_code == 401  # no X-JustCreate-UI
    assert client.get("/ui/api/state", headers={**UI, "Host": "evil.test"}).status_code == 403  # DNS rebinding
    assert client.post("/ui/api/settings", json={"CRASH_REPORTS": True},
                       headers={**UI, "Origin": "https://evil.test"}).status_code == 403


def test_keys_go_to_the_keychain_and_only_a_hint_comes_back(ui_app):
    client, home, _, _, reloads = ui_app
    sign_in(client)
    response = client.post("/ui/api/keys", json={"name": "GROQ_API_KEY", "value": "gsk_abcdefghijklmnop"}, headers=UI)
    assert response.json() == {"ok": True, "hint": "…mnop"} and reloads
    assert keychain.get_secret("GROQ_API_KEY") == "gsk_abcdefghijklmnop"
    state = client.get("/ui/api/state", headers=UI).json()
    assert state["keys"]["GROQ_API_KEY"] == "…mnop" and "gsk_abcdefghijklmnop" not in json.dumps(state)
    assert not (home / "settings.json").exists() or "gsk_" not in (home / "settings.json").read_text()
    assert client.post("/ui/api/keys", json={"name": "PATH", "value": "x"}, headers=UI).status_code == 400
    client.post("/ui/api/keys", json={"name": "GROQ_API_KEY", "value": ""}, headers=UI)
    assert keychain.get_secret("GROQ_API_KEY") is None


def test_settings_validation_and_crash_opt_in(ui_app):
    client, home, _, _, reloads = ui_app
    sign_in(client)
    assert client.post("/ui/api/settings", json={"HF_BASE_URL": "http://gw.test/v1"}, headers=UI).status_code == 400
    assert client.post("/ui/api/settings", json={"LLM_PROVIDER": "openai"}, headers=UI).status_code == 400
    assert client.post("/ui/api/settings", json={"CRASH_REPORTS": True, "LLM_PROVIDER": "groq"}, headers=UI).json() == {"ok": True}
    assert config.read_saved(home) == {"CRASH_REPORTS": "1", "LLM_PROVIDER": "groq"}
    assert client.get("/ui/api/state", headers=UI).json()["crash"]["enabled"] is True
    for invalid in ({"CRASH_REPORTS": "false"}, {"HF_BASE_URL": "https://[broken"}, {"HF_MODEL": []},
                    {"HF_API_KEY": "should-go-to-keychain"}):
        assert client.post("/ui/api/settings", json={"LLM_PROVIDER": "gemini", **invalid}, headers=UI).status_code == 400
    assert config.read_saved(home)["LLM_PROVIDER"] == "groq" and len(reloads) == 1
    big = json.dumps({"HF_MODEL": "x" * 20_000})
    assert client.post("/ui/api/settings", content=big, headers=UI).status_code == 413
    assert client.post("/ui/api/settings", content="[1]", headers=UI).status_code == 400


def test_crash_opt_out_overrides_env_file_at_the_app_home(ui_app, monkeypatch):
    client, home, *_ = ui_app
    root = home / "repo"
    env_file = root / "apps" / "worker" / ".env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("CRASH_REPORTS=1\n", encoding="utf-8")
    monkeypatch.setattr(config, "ROOT", root)
    monkeypatch.setenv("JUSTCREATE_HOME", str(home / "other-home"))
    sign_in(client)
    assert client.get("/ui/api/state", headers=UI).json()["crash"]["enabled"] is True
    assert client.post("/ui/api/settings", json={"CRASH_REPORTS": False}, headers=UI).json() == {"ok": True}
    assert config.read_saved(home)["CRASH_REPORTS"] == "0"
    assert client.get("/ui/api/state", headers=UI).json()["crash"]["enabled"] is False


def test_provider_clients_follow_credential_changes(monkeypatch):
    import groq
    from google import genai

    monkeypatch.setattr(groq, "Groq", lambda **kwargs: kwargs)
    monkeypatch.setattr(genai, "Client", lambda **kwargs: kwargs)
    for client, timeouts in ((llm._groq_client, (120, 10)), (llm._gemini_client, (120,))):
        try:
            original = client("old-key", *timeouts)
            assert client("old-key", *timeouts) is original
            assert client("new-key", *timeouts)["api_key"] == "new-key"
        finally:
            client.cache_clear()


def test_gateway_sign_in_and_out(ui_app):
    client, home, calls, _, _ = ui_app
    sign_in(client)
    bad = client.post("/ui/api/gateway/login", json={"url": "https://gw.test", "email": "a@b.c", "password": "nope"}, headers=UI)
    assert bad.status_code == 400 and bad.json()["error"] == "Wrong email or password."
    insecure = client.post("/ui/api/gateway/login", json={"url": "http://gw.test", "email": "a@b.c", "password": "right"}, headers=UI)
    assert insecure.status_code == 400 and "https" in insecure.json()["error"]
    ok = client.post("/ui/api/gateway/login", json={"url": "https://gw.test/v1/", "email": "a@b.c", "password": "right"}, headers=UI)
    assert ok.json() == {"ok": True}
    assert keychain.get_secret("HF_API_KEY") == "jcg_newtoken1234567"
    saved = config.read_saved(home)
    assert saved["LLM_PROVIDER"] == "hf" and saved["HF_BASE_URL"] == "https://gw.test/v1" and "jcg_" not in json.dumps(saved)
    state = client.get("/ui/api/state", headers=UI).json()
    assert state["gateway"] == {"url": "https://gw.test", "email": "a@b.c", "signed_in": True}
    assert state["routing"]["spec"] == "hf"
    assert client.post("/ui/api/gateway/logout", json={}, headers=UI).json() == {"ok": True}
    assert calls[-1][0] == "/v1/auth/logout" and calls[-1][1]["authorization"] == "Bearer jcg_newtoken1234567"
    assert keychain.get_secret("HF_API_KEY") is None and config.read_saved(home) == {}


def test_metrics_and_logs_endpoints(ui_app):
    client, home, _, store, _ = ui_app
    sign_in(client)
    store.record_usage("hf", "jc/ft", "spec", 100, 20)
    with metrics.llm_call("hf", "jc/ft", "spec"):
        metrics.usage(100, 20)
    data = client.get("/ui/api/metrics", headers=UI).json()
    assert data["llm"]["hf"]["calls"] == 1 and data["usage"][0]["output_tokens"] == 20
    (home / "logs").mkdir()
    (home / "logs" / "app.log").write_text(json.dumps({"level": "error", "msg": "bad", "request_id": "j9"}) + "\n" +
                                           json.dumps({"level": "info", "msg": "fine"}) + "\n")
    got = client.get("/ui/api/logs?level=error", headers=UI).json()["entries"]
    assert [e["msg"] for e in got] == ["bad"]
    assert [e["msg"] for e in client.get("/ui/api/logs?request_id=j9", headers=UI).json()["entries"]] == ["bad"]


def test_desktop_app_records_usage_and_serves_the_page(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from worker import desktop

    monkeypatch.setattr(config, "ROOT", tmp_path / "no-repo")
    monkeypatch.setenv("JUSTCREATE_HOME", str(tmp_path))
    settings = dataclasses.replace(config.load_settings(require_supabase=False), local_home=str(tmp_path),
                                   local_store=True, job_store="sqlite", job_db_path=str(tmp_path / "jobs.db"))
    app = desktop.create_app(settings, "tok", tmp_path)
    try:
        with metrics.llm_call("groq", "qwen/q", "analysis"):
            metrics.usage(300, 40)
        assert app.state.store.usage()[0] | {"day": None} == {
            "day": None, "provider": "groq", "model": "qwen/q", "task": "analysis", "requests": 1,
            "input_tokens": 300, "output_tokens": 40}
        client = TestClient(app, base_url="http://127.0.0.1:1")
        sign_in_path = client.post("/ui/session", headers={"X-JustCreate-Sync": "tok"}).json()["path"]
        assert client.get(sign_in_path).status_code == 200
        config.save_settings(tmp_path, {"CRASH_REPORTS": "1"})
        client.post("/ui/api/settings", json={"CRASH_REPORTS": True}, headers=UI)
        assert app.state.settings.crash_reports and app.state.settings.job_store == "sqlite"
    finally:
        app.state.store.close()


def test_open_in_browser_asks_the_running_app_for_a_link(monkeypatch):
    from worker import ui

    def fake_post(url, headers, timeout, trust_env):
        assert url == "http://127.0.0.1:4321/ui/session" and headers == {"X-JustCreate-Sync": "tok"}
        return httpx.Response(200, json={"path": "/ui/open?code=abc"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(ui.httpx, "post", fake_post)
    opened = []
    assert ui.open_in_browser({"port": 4321, "token": "tok"}, opener=opened.append)
    assert opened == ["http://127.0.0.1:4321/ui/open?code=abc"]


def test_open_in_browser_uses_the_app_window_and_falls_back_to_the_browser(monkeypatch):
    import webbrowser

    from worker import ui

    def fake_post(url, headers, timeout, trust_env):
        return httpx.Response(200, json={"path": "/ui/open?code=abc"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(ui.httpx, "post", fake_post)
    windows, browser = [], []
    monkeypatch.setattr(webbrowser, "open", browser.append)
    monkeypatch.setattr(ui, "open_window", lambda url: windows.append(url) or True)
    assert ui.open_in_browser({"port": 4321, "token": "tok"})
    assert windows == ["http://127.0.0.1:4321/ui/open?code=abc"] and browser == []

    monkeypatch.setattr(ui, "open_window", lambda url: False)  # Linux, or no WebView2 runtime
    assert ui.open_in_browser({"port": 4321, "token": "tok"})
    assert browser == ["http://127.0.0.1:4321/ui/open?code=abc"]


def test_open_window_without_a_toolkit_says_so(monkeypatch):
    import sys

    from worker import ui

    monkeypatch.setitem(sys.modules, "webview", None)  # import fails
    assert ui.open_window("http://127.0.0.1:1/ui/") is False


def test_open_window_allows_downloads(monkeypatch):
    """pywebview blocks downloads by default: every Download button would do nothing."""
    import sys
    from types import SimpleNamespace

    from worker import ui

    class Events:
        def __init__(self):
            self.restored = self

        def __iadd__(self, _):
            return self

    fake = SimpleNamespace(settings={"ALLOW_DOWNLOADS": False},
                           create_window=lambda *a, **k: SimpleNamespace(events=Events()),
                           start=lambda **k: None)
    monkeypatch.setitem(sys.modules, "webview", fake)
    assert ui.open_window("http://127.0.0.1:1/ui/") is True
    assert fake.settings["ALLOW_DOWNLOADS"] is True
