from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway.app import create_app
from gateway.config import Settings
from gateway.store import Store

BASE = Settings(hf_base_url="https://hf.test/v1", hf_api_key="hf_secret", hf_model="org/justcreate-4b", db_path=":memory:",
                signup="open", daily_tokens=10_000, user_rpm=1000, user_concurrency=4, auth_per_minute=1000)
PASSWORD = "correct horse battery"


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc).timestamp()
        self.mono = 1000.0

    def time(self):
        return self.now

    def monotonic(self):
        return self.mono

    def advance(self, seconds: float):
        self.now += seconds
        self.mono += seconds


class Upstream:
    """A fake HF endpoint. `reply` decides each answer; every request is kept in `seen`."""

    def __init__(self):
        self.seen: list[httpx.Request] = []
        self.reply = self.ok

    @staticmethod
    def ok(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("stream"):
            return sse([{"choices": [{"delta": {"content": '{"a": '}}]},
                        {"choices": [{"delta": {"content": "1}"}, "finish_reason": "stop"}]},
                        {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 7}}])
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"a": 1}'}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 20}})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return self.reply(request)

    @property
    def last(self) -> dict:
        return json.loads(self.seen[-1].content)


def sse(chunks: list[dict], done: bool = True) -> httpx.Response:
    text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, content=text.encode(), headers={"content-type": "text/event-stream"})


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def upstream():
    return Upstream()


@pytest.fixture
def make(clock, upstream):
    """make(**settings) → (TestClient, Store)."""
    clients = []

    def build(**overrides):
        settings = replace(BASE, **overrides)
        store = Store(":memory:", clock=clock.time)
        app = create_app(settings, store=store, transport=httpx.MockTransport(upstream.handler),
                         clock=clock.time, monotonic=clock.monotonic)
        client = TestClient(app)
        clients.append(client)
        return client, store

    yield build
    for c in clients:
        c.close()


@pytest.fixture
def client(make):
    return make()[0]


def signup(client: TestClient, email: str = "ana@example.com", **extra) -> str:
    r = client.post("/v1/auth/signup", json={"email": email, "password": PASSWORD, **extra})
    assert r.status_code == 201, r.text
    return r.json()["token"]


def chat(client: TestClient, token: str, body: dict | None = None, **headers):
    body = body or {"model": "whatever", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hello"}]}
    return client.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {token}", **headers})
