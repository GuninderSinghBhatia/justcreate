"""Keep plan credentials scoped to the desktop app and accept only completed responses."""

import base64
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from worker import chatgpt_plan as plan


def test_loopback_login_rejects_the_wrong_state_and_exchanges_the_code(monkeypatch):
    authorization = {}
    callbacks = []

    def browser(url):
        authorization.update({k: values[0] for k, values in parse_qs(urlsplit(url).query).items()})
        callbacks.append(pool.submit(redirect))
        return True

    def redirect():
        uri = authorization["redirect_uri"]
        rejected = httpx.get(uri, params={"state": "wrong", "code": "ignored"}, timeout=4)
        result = httpx.get(uri, params={"state": authorization["state"], "code": "good", "client_id": "issued"}, timeout=4)
        assert rejected.status_code == 400 and result.status_code == 200

    def exchange(data):
        assert data["code"] == "good" and data["client_id"] == "issued"
        assert data["redirect_uri"] == authorization["redirect_uri"]
        digest = hashlib.sha256(data["code_verifier"].encode()).digest()
        assert authorization["code_challenge"] == base64.urlsafe_b64encode(digest).decode().rstrip("=")
        return {"access_token": "access"}

    monkeypatch.setattr(plan.webbrowser, "open", browser)
    monkeypatch.setattr(plan, "_token", exchange)
    with ThreadPoolExecutor(max_workers=1) as pool:
        client, tokens, nonce = plan._authorize({"host": "urn:uuid:host"})
        callbacks[0].result()
    assert client == "issued" and tokens == {"access_token": "access"}
    assert authorization["nonce"] == nonce and plan.PLAN_SCOPE in authorization["scope"].split()


def test_plan_tokens_refresh_and_keep_their_connection(tmp_path, monkeypatch):
    original = {
        "host": "urn:uuid:host", "client_id": "client", "models": [{"id": "gpt", "label": "GPT"}],
        "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": 0, "scope": plan.PLAN_SCOPE,
    }
    plan._vault(tmp_path, original)
    assert b"old-refresh" not in (tmp_path / "chatgpt.enc").read_bytes()
    assert "access_token" not in plan.Login(tmp_path).state()
    with pytest.raises(plan.PlanError, match="queue generation again"):
        plan._access(tmp_path, "different-client", "gpt")
    with pytest.raises(plan.PlanError, match="Choose a model"):
        plan._access(tmp_path, "client", "unavailable")

    def refresh(data):
        assert data == {"grant_type": "refresh_token", "client_id": "client", "refresh_token": "old-refresh"}
        return {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 900}

    monkeypatch.setattr(plan, "_token", refresh)
    assert plan._access(tmp_path, "client", "gpt") == "new-access"
    assert plan._vault(tmp_path)["refresh_token"] == "new-refresh"
    assert plan._vault(tmp_path)["expires_at"] > time.time()


@pytest.mark.parametrize("terminal", ["response.completed", "response.failed", None])
def test_inference_requires_completed_response(monkeypatch, tmp_path, terminal):
    monkeypatch.setattr(plan, "_access", lambda *_: "plan-token")
    events = [{"type": "response.output_text.delta", "delta": "Design"}]
    if terminal:
        events.append({"type": terminal, "response": {"error": {"code": "subscription_sharing_usage_limit_exceeded"}}})

    def send(request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["authorization"] == "Bearer plan-token"
        body = json.loads(request.content)
        assert body["model"] == "gpt" and body["stream"] is True and body["store"] is False
        return httpx.Response(200, text="".join("data: " + json.dumps(event) + "\n\n" for event in events))

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        monkeypatch.setattr(plan.httpx, "stream", client.stream)
        args = (tmp_path, "client", "gpt", "Write Markdown", [{"type": "input_text", "text": "Context"}], 5)
        if terminal == "response.completed":
            assert plan.complete(*args) == "Design"
        elif terminal == "response.failed":
            with pytest.raises(plan.PlanError, match="Manage usage"):
                plan.complete(*args)
        else:
            with pytest.raises(RuntimeError, match="before completion"):
                plan.complete(*args)
