"""The model path end to end: worker LLM client → real gateway process → mock HF endpoint, with
the fallback provider (Claude, mocked) behind it.

Contract: what the endpoint receives and what the gateway returns match contract.py.
Faults: 429, 503, timeouts, bad JSON, truncated stream, no JSON-schema mode, endpoint down,
gateway down, daily budget used up. Each one ends with a valid answer from the right provider.
"""

from __future__ import annotations

import os

import httpx
import pytest
from pydantic import BaseModel

import contract
from conftest import UPSTREAM_KEY, UPSTREAM_MODEL, free_port, worker_settings
from mock_hf import Fault


class Name(BaseModel):
    name: str


def ask(settings, on_text=None) -> Name:
    from worker import llm

    task = "spec" if on_text else "naming"
    return llm.structured(settings, task, "Name this cluster of references.", "references: …", Name, on_text=on_text)


def chat_body(stream: bool = False) -> dict:
    return {"model": "anything", "stream": stream, "max_tokens": 64,
            "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hello"}]}


# ---------- contract ----------

def test_mock_endpoint_speaks_the_contract(mock):
    r = httpx.post(f"{mock.url}/v1/chat/completions", json=chat_body(), trust_env=False)
    assert contract.check_completion(r.json()) == []
    r = httpx.post(f"{mock.url}/v1/chat/completions",
                   json={**chat_body(True), "stream_options": {"include_usage": True}}, trust_env=False)
    assert contract.check_stream(r.text) == []


def test_gateway_relays_the_contract(gateway, mock):
    headers = {"Authorization": f"Bearer {gateway.signup()}"}
    r = httpx.post(f"{gateway.url}/v1/chat/completions", json=chat_body(), headers=headers, trust_env=False)
    assert r.status_code == 200 and contract.check_completion(r.json()) == []

    r = httpx.post(f"{gateway.url}/v1/chat/completions", json=chat_body(True), headers=headers, trust_env=False)
    assert r.status_code == 200 and contract.check_stream(r.text) == []
    chunks, _, _ = contract.parse_sse(r.text)
    assert any(c.get("usage") for c in chunks), "the gateway asks for usage and relays it"

    mock.state.faults.append(Fault.status(429, retry_after="7"))
    r = httpx.post(f"{gateway.url}/v1/chat/completions", json=chat_body(), headers=headers, trust_env=False)
    assert r.status_code == 429 and contract.check_retry_after(r.headers.get("retry-after")) == []


def test_worker_request_arrives_as_contracted(gateway, mock):
    token = gateway.signup()
    assert ask(worker_settings(gateway.url, token)).name == "Quiet Brutalism"

    [seen] = mock.state.chats()
    assert contract.check_request(seen.body, seen.headers, model=UPSTREAM_MODEL, key=UPSTREAM_KEY) == []
    assert seen.body["response_format"]["type"] == "json_schema"
    assert seen.headers.get("idempotency-key"), "the worker's idempotency key is passed on"
    assert token not in str(seen.headers), "the user's gateway token never reaches the endpoint"


@pytest.mark.skipif(not os.environ.get("E2E_LIVE_BASE_URL"), reason="set E2E_LIVE_BASE_URL / _API_KEY / _MODEL to check a real endpoint")
def test_live_endpoint_speaks_the_contract():
    """Against the real HF endpoint (or the deployed gateway): E2E_LIVE_BASE_URL is its …/v1 URL."""
    base, key = os.environ["E2E_LIVE_BASE_URL"].rstrip("/"), os.environ.get("E2E_LIVE_API_KEY", "")
    body = {**chat_body(), "model": os.environ.get("E2E_LIVE_MODEL", "tgi"),
            "messages": [{"role": "user", "content": 'Reply with {"name": "ok"} only.'}]}
    headers = {"Authorization": f"Bearer {key}"}
    with httpx.Client(timeout=httpx.Timeout(300, connect=10)) as client:
        r = client.post(f"{base}/chat/completions", json=body, headers=headers)
        assert r.status_code == 200, r.text[:300]
        assert contract.check_completion(r.json()) == []
        r = client.post(f"{base}/chat/completions", json={**body, "stream": True, "stream_options": {"include_usage": True}},
                        headers=headers)
        assert r.status_code == 200, r.text[:300]
        assert contract.check_stream(r.text) == []
        schema = {"type": "json_schema", "json_schema": {"name": "Name", "strict": True, "schema": {
            "type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"], "additionalProperties": False}}}
        r = client.post(f"{base}/chat/completions", json={**body, "response_format": schema}, headers=headers)
        # 200 = JSON-schema mode works; 400/422 naming response_format = the worker's prompt fallback takes over.
        assert r.status_code == 200 or (r.status_code in (400, 422) and "response_format" in r.text.lower()), r.text[:300]


# ---------- faults ----------

def providers_called(mock) -> list[str]:
    return ["anthropic" if s.path.endswith("/messages") else "hf" for s in mock.state.seen]


def test_429_with_retry_after_is_waited_out(gateway, mock, sleeps):
    mock.state.faults.append(Fault.status(429, retry_after="1"))
    assert ask(worker_settings(gateway.url, gateway.signup())).name == "Quiet Brutalism"
    assert providers_called(mock) == ["hf", "hf"]
    assert sleeps and sleeps[0] >= 1, "the endpoint's Retry-After, relayed by the gateway, is honoured"
    from worker import metrics
    assert metrics.snapshot()["llm"]["hf"]["retries"] == 1


def test_503_while_loading_is_retried(gateway, mock):
    mock.state.faults.extend([Fault.status(503, retry_after="1"), Fault.status(503)])
    assert ask(worker_settings(gateway.url, gateway.signup())).name == "Quiet Brutalism"
    assert providers_called(mock) == ["hf", "hf", "hf"]


def test_endpoint_timeout_becomes_504_and_is_retried(gateway, mock):
    mock.state.faults.append(Fault.hang(5))  # longer than GATEWAY_READ_TIMEOUT=3
    settings = worker_settings(gateway.url, gateway.signup())
    assert ask(settings).name == "Quiet Brutalism"
    keys = [s.headers.get("idempotency-key") for s in mock.state.chats()]
    assert len(keys) == 2 and keys[0] == keys[1], "a retry of the same request keeps its idempotency key"


def test_worker_read_timeout_is_retried(gateway, mock):
    mock.state.faults.append(Fault.hang(2.5))  # under the gateway's limit, over the worker's
    settings = worker_settings(gateway.url, gateway.signup(), llm_read_timeout=1.0)
    assert ask(settings).name == "Quiet Brutalism"
    assert len(mock.state.chats()) == 2


def test_bad_json_is_asked_for_once_more(gateway, mock):
    mock.state.faults.append(Fault.bad_json())
    assert ask(worker_settings(gateway.url, gateway.signup())).name == "Quiet Brutalism"
    keys = [s.headers.get("idempotency-key") for s in mock.state.chats()]
    assert len(keys) == 2 and keys[0] != keys[1], "the re-ask is a new request with a new key"


def test_truncated_stream_is_retried_and_partials_were_shown(gateway, mock):
    mock.state.faults.append(Fault.truncate())
    partials: list[str] = []
    assert ask(worker_settings(gateway.url, gateway.signup()), on_text=partials.append).name == "Quiet Brutalism"
    chats = mock.state.chats()
    assert len(chats) == 2 and all(c.body.get("stream") for c in chats)
    assert contract.check_request(chats[0].body, chats[0].headers) == [], "the gateway adds include_usage"
    assert partials and partials[-1] == '{"name": "Quiet Brutalism"}'
    assert any(len(p) < len(partials[-1]) for p in partials), "the user saw the reply grow"


def test_endpoint_without_json_schema_mode_gets_the_schema_in_the_prompt(gateway, mock):
    mock.state.faults.append(Fault.no_schema())
    assert ask(worker_settings(gateway.url, gateway.signup())).name == "Quiet Brutalism"
    first, second = mock.state.chats()
    assert "response_format" in first.body and "response_format" not in second.body
    assert "JSON schema" in second.body["messages"][0]["content"]


def test_endpoint_down_falls_back_to_the_other_provider(gateway, mock):
    settings = worker_settings(gateway.url, gateway.signup(), llm_max_retries=2)
    mock.state.faults.extend([Fault.status(503)] * 3)
    assert ask(settings).name == "Quiet Brutalism"
    assert providers_called(mock) == ["hf", "hf", "hf", "anthropic"]


def test_gateway_down_falls_back_to_the_other_provider(mock):
    settings = worker_settings(f"http://127.0.0.1:{free_port()}", "jcg_nobody", llm_max_retries=1)
    assert ask(settings).name == "Quiet Brutalism"
    assert providers_called(mock) == ["anthropic"]


def test_daily_budget_used_up_falls_back_at_once(gateway, mock, sleeps):
    email = f"budget-{os.getpid()}@example.com"
    settings = worker_settings(gateway.url, gateway.signup(email))
    gateway.cli("budget", email, "1")
    assert ask(settings).name == "Quiet Brutalism"  # the first call is let through, then counted
    mock.reset()
    sleeps.clear()
    assert ask(settings).name == "Quiet Brutalism"
    assert providers_called(mock) == ["anthropic"], "over budget: the endpoint is not called"
    assert not sleeps, "a Retry-After until midnight is not waited out: straight to the fallback"


def test_gateway_logs_carry_no_content_or_keys(gateway, mock):
    token = gateway.signup()
    secret_prompt = "references: SECRET-PROMPT-TEXT"
    from worker import llm
    llm.structured(worker_settings(gateway.url, token), "naming", "sys", secret_prompt, Name)
    text = gateway.log.read_text(encoding="utf-8", errors="replace")
    for leaked in ("SECRET-PROMPT-TEXT", "Quiet Brutalism", UPSTREAM_KEY, token):
        assert leaked not in text, f"{leaked[:12]}… in the gateway log"
    assert gateway.log_lines(), "the gateway writes JSON log lines"
