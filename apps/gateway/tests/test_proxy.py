import json
import logging

import httpx
import pytest

from gateway.app import JsonFormatter, estimate_prompt
from gateway.limits import InFlight, RateLimiter, seconds_to_reset

from conftest import chat, signup, sse

SECRET_PROMPT = "my secret moodboard prompt"


def me(client, token):
    return client.get("/v1/me", headers={"Authorization": f"Bearer {token}"}).json()


def test_forwards_with_our_key_and_model(client, upstream):
    token = signup(client)
    r = chat(client, token, {"model": "anything", "n": 3, "user": "x", "max_tokens": 99_999, "temperature": 0.3,
                             "response_format": {"type": "json_object"}, "messages": [{"role": "user", "content": "hi"}]},
             **{"Idempotency-Key": "job-1-abc", "X-Request-ID": "req-42"})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == '{"a": 1}'
    assert r.headers["x-request-id"] == "req-42"
    sent = upstream.seen[-1]
    assert str(sent.url) == "https://hf.test/v1/chat/completions"
    assert sent.headers["authorization"] == "Bearer hf_secret"  # never the user's token
    assert sent.headers["idempotency-key"] == "job-1-abc" and sent.headers["x-request-id"] == "req-42"
    body = upstream.last
    assert body["model"] == "org/justcreate-4b" and body["max_tokens"] == 8192
    assert "n" not in body and "user" not in body and "stream_options" not in body
    assert body["temperature"] == 0.3 and body["response_format"] == {"type": "json_object"}


def test_max_completion_tokens_becomes_max_tokens(client, upstream):
    token = signup(client)
    chat(client, token, {"messages": [{"role": "user", "content": "x"}], "max_completion_tokens": 500})
    assert upstream.last["max_tokens"] == 500 and "max_completion_tokens" not in upstream.last


def test_usage_is_recorded_and_shown(client):
    token = signup(client)
    chat(client, token)
    chat(client, token)
    today = me(client, token)
    assert today["today"] == {"requests": 2, "errors": 0, "prompt_tokens": 200, "completion_tokens": 40, "tokens": 240}
    assert today["daily_tokens"] == 10_000 and today["remaining_tokens"] == 9_760
    assert today["resets_at"].startswith("2026-12-13T00:00:00")


def test_usage_is_estimated_when_the_endpoint_sends_none(client, upstream):
    token = signup(client)
    upstream.reply = lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "x" * 400}}]})
    chat(client, token, {"messages": [{"role": "user", "content": "y" * 800}]})
    assert me(client, token)["today"]["tokens"] == 200 + 100


def test_streaming_passes_events_through_and_counts_usage(client, upstream):
    token = signup(client)
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": True, "stream_options": {"include_usage": False}}
    with client.stream("POST", "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {token}"}) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        lines = list(r.iter_lines())
    data = [line[6:] for line in lines if line.startswith("data: ")]
    assert data[-1] == "[DONE]"
    assert "".join(json.loads(d)["choices"][0]["delta"]["content"] for d in data[:2]) == '{"a": 1}'
    assert "" in lines  # event separators kept
    assert upstream.last["stream"] is True and upstream.last["stream_options"] == {"include_usage": True}
    assert me(client, token)["today"]["tokens"] == 127


def test_stream_without_usage_is_estimated(client, upstream):
    token = signup(client)
    upstream.reply = lambda r: sse([{"choices": [{"delta": {"content": "z" * 80}, "finish_reason": "stop"}]}])
    with client.stream("POST", "/v1/chat/completions", json={"messages": [{"role": "user", "content": "q" * 40}], "stream": True},
                       headers={"Authorization": f"Bearer {token}"}) as r:
        r.read()
    assert me(client, token)["today"]["tokens"] == 10 + 20


class Broken(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'data: {"choices": [{"delta": {"content": "{\\"a\\""}}]}\n\n'
        raise httpx.ReadError("connection reset")


def test_cut_stream_ends_with_an_error_event(client, upstream):
    token = signup(client)
    upstream.reply = lambda r: httpx.Response(200, stream=Broken(), headers={"content-type": "text/event-stream"})
    with client.stream("POST", "/v1/chat/completions", json={"messages": [{"role": "user", "content": "q"}], "stream": True},
                       headers={"Authorization": f"Bearer {token}"}) as r:
        lines = [line for line in r.iter_lines() if line.startswith("data: ")]
    assert json.loads(lines[-1][6:])["error"]["code"] == "upstream_stream_cut"
    assert me(client, token)["today"]["errors"] == 1


def test_endpoint_refusing_json_schema_passes_through(client, upstream):
    """The worker reads this body to switch to schema-in-the-prompt mode."""
    token = signup(client)
    upstream.reply = lambda r: httpx.Response(422, json={"error": "response_format json_schema is not supported"})
    r = chat(client, token)
    assert r.status_code == 422 and "json_schema" in r.text


def test_busy_endpoint_keeps_status_and_retry_after(client, upstream):
    token = signup(client)
    upstream.reply = lambda r: httpx.Response(503, text="Model is loading", headers={"Retry-After": "20"})
    r = chat(client, token)
    assert r.status_code == 503 and r.headers["retry-after"] == "20" and r.json()["error"]["code"] == "upstream_busy"
    upstream.reply = lambda r: httpx.Response(429, text="slow down")
    assert chat(client, token).status_code == 429


def test_endpoint_refusing_our_key_hides_details(client, upstream, caplog):
    token = signup(client)
    upstream.reply = lambda r: httpx.Response(401, text="Invalid token hf_secret")
    r = chat(client, token)
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_config"
    assert "hf_secret" not in r.text


@pytest.mark.parametrize("exc, status, code", [
    (httpx.ReadTimeout("slow"), 504, "upstream_timeout"),
    (httpx.ConnectError("refused"), 502, "upstream_unreachable"),
])
def test_transport_failures(client, upstream, exc, status, code):
    token = signup(client)

    def fail(request):
        raise exc
    upstream.reply = fail
    r = chat(client, token)
    assert r.status_code == status and r.json()["error"]["code"] == code
    assert me(client, token)["today"]["errors"] == 1


def test_other_endpoint_errors_become_502(client, upstream):
    token = signup(client)
    upstream.reply = lambda r: httpx.Response(500, text="boom")
    assert chat(client, token).status_code == 502


@pytest.mark.parametrize("body, status", [
    (b"not json", 400),
    (b"[1, 2]", 400),
    (json.dumps({"messages": []}).encode(), 400),
    (json.dumps({"messages": [{"content": "no role"}]}).encode(), 400),
    (json.dumps({"messages": [{"role": "user", "content": "x"}], "max_tokens": -5}).encode(), 400),
    (json.dumps({"messages": [{"role": "user", "content": "x" * 3000}]}).encode(), 413),
])
def test_bad_requests_never_reach_the_endpoint(make, upstream, body, status):
    client, _ = make(max_body_bytes=2048)
    token = signup(client)
    r = client.post("/v1/chat/completions", content=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    assert r.status_code == status
    assert upstream.seen == []


def test_daily_budget(make, clock, upstream):
    client, store = make(daily_tokens=300)
    token = signup(client)
    assert chat(client, token).status_code == 200  # 120 used
    assert chat(client, token).status_code == 200  # 240 used
    r = chat(client, token, {"messages": [{"role": "user", "content": "x" * 400}]})  # 240 + 100 > 300
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_budget_exceeded"
    assert int(r.headers["retry-after"]) == 14 * 3600 + 1  # to 00:00 UTC (it's 10:00); the worker falls back at once
    assert len(upstream.seen) == 2
    clock.advance(14 * 3600)
    assert chat(client, token).status_code == 200  # a new day


def test_per_user_budget_override(make):
    client, store = make(daily_tokens=100_000)
    token = signup(client)
    user, _ = store.user_by_email("ana@example.com")
    store.set_budget(user.id, 50)
    assert chat(client, token).status_code == 200
    assert chat(client, token).json()["error"]["code"] == "daily_budget_exceeded"
    assert me(client, token)["daily_tokens"] == 50


def test_global_budget(make):
    client, _ = make(global_daily_tokens=240)
    a, b = signup(client, "a@example.com"), signup(client, "b@example.com")
    assert chat(client, a).status_code == 200
    assert chat(client, b).status_code == 200
    r = chat(client, a)
    assert r.status_code == 429 and r.json()["error"]["code"] == "service_budget_exceeded"


def test_requests_per_minute(make, clock):
    client, _ = make(user_rpm=2)
    token, other = signup(client), signup(client, "bo@example.com")
    assert chat(client, token).status_code == 200
    assert chat(client, token).status_code == 200
    r = chat(client, token)
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited" and r.headers["retry-after"] == "31"
    assert chat(client, other).status_code == 200  # per user
    clock.advance(30)
    assert chat(client, token).status_code == 200


def test_in_flight_slots_are_released(make, upstream):
    client, _ = make(user_concurrency=1)
    token = signup(client)
    for reply in (lambda r: httpx.Response(500), lambda r: httpx.Response(422, json={}), None):
        upstream.reply = reply or upstream.ok
        chat(client, token)
    with client.stream("POST", "/v1/chat/completions", json={"messages": [{"role": "user", "content": "q"}], "stream": True},
                       headers={"Authorization": f"Bearer {token}"}) as r:
        r.read()
    assert chat(client, token).status_code == 200


def test_in_flight_limit():
    slots = InFlight(2)
    assert slots.acquire(1) and slots.acquire(1) and not slots.acquire(1)
    assert slots.acquire(2)  # per user
    slots.release(1)
    assert slots.acquire(1)


def test_rate_limiter_refills():
    now = [0.0]
    limiter = RateLimiter(60, clock=lambda: now[0])
    assert all(limiter.hit("k") == 0 for _ in range(60))
    assert limiter.hit("k") == pytest.approx(1.0)
    now[0] += 1
    assert limiter.hit("k") == 0
    assert RateLimiter(0).hit("k") == 0  # 0 = off


def test_seconds_to_reset_at_midnight_edges():
    from datetime import datetime, timezone
    assert seconds_to_reset(datetime(2026, 1, 1, 23, 59, 59, tzinfo=timezone.utc).timestamp()) == 2
    assert seconds_to_reset(datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc).timestamp()) == 86401


def test_estimate_prompt_counts_text_and_images():
    messages = [{"role": "system", "content": "a" * 40},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:..."}}, {"type": "text", "text": "b" * 8}]}]
    assert estimate_prompt(messages) == 12 + 1000


def test_logs_hold_no_content_or_keys(client, upstream, caplog):
    caplog.set_level(logging.INFO, logger="gateway")
    token = signup(client)
    chat(client, token, {"messages": [{"role": "user", "content": SECRET_PROMPT}]})
    upstream.reply = lambda r: httpx.Response(401, text="bad key hf_secret")
    chat(client, token, {"messages": [{"role": "user", "content": SECRET_PROMPT}]})
    lines = [JsonFormatter().format(r) for r in caplog.records]
    text = "\n".join(lines)
    assert any('"msg": "chat"' in line and '"prompt_tokens": 100' in line and '"request_id"' in line for line in lines)
    for secret in (SECRET_PROMPT, "hf_secret", token, '{"a": 1}'):
        assert secret not in text


def test_models_and_health(client):
    token = signup(client)
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).json()["data"][0]["id"] == "org/justcreate-4b"
    assert client.get("/v1/models").status_code == 401
    assert client.get("/health").json()["ok"] is True
