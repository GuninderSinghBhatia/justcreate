"""A mock Hugging Face Inference Endpoint (OpenAI-compatible chat completions) and a mock Anthropic
Messages API, as a real HTTP server, so the real gateway process can forward to it.

Every request is kept in `seen`. `faults` is a queue: each chat request takes the next fault, or
answers normally once it is empty. Faults:

    Fault.status(429, retry_after="1")   an error status (body names it), Retry-After if given
    Fault.hang(5)                        wait this long before answering (timeouts)
    Fault.bad_json()                     200 with a reply that isn't JSON
    Fault.truncate()                     streamed: two chunks, then the connection closes (no finish, no [DONE])
    Fault.no_schema()                    400 naming response_format, like an endpoint without JSON-schema mode

The answers follow contract.py: the parts of the OpenAI chat completions shape the worker and the
gateway read.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class Fault:
    kind: str
    code: int = 0
    seconds: float = 0.0
    retry_after: str | None = None

    @staticmethod
    def status(code: int, retry_after: str | None = None) -> "Fault":
        return Fault("status", code=code, retry_after=retry_after)

    @staticmethod
    def hang(seconds: float) -> "Fault":
        return Fault("hang", seconds=seconds)

    @staticmethod
    def bad_json() -> "Fault":
        return Fault("bad_json")

    @staticmethod
    def truncate() -> "Fault":
        return Fault("truncate")

    @staticmethod
    def no_schema() -> "Fault":
        return Fault("no_schema")


@dataclass
class Seen:
    path: str
    headers: dict[str, str]
    body: dict


@dataclass
class MockState:
    answer: str = '{"name": "Quiet Brutalism"}'  # the reply text (JSON for the test schema)
    faults: deque = field(default_factory=deque)
    seen: list[Seen] = field(default_factory=list)
    delay: float = 0.0  # added to every chat answer (load tests)
    lock: threading.Lock = field(default_factory=threading.Lock)
    in_flight: int = 0
    max_in_flight: int = 0

    def chats(self) -> list[Seen]:
        return [s for s in self.seen if s.path.endswith("/chat/completions")]

    def next_fault(self) -> Fault | None:
        with self.lock:
            return self.faults.popleft() if self.faults else None


def _usage(body: dict, text: str) -> dict:
    prompt = sum(len(json.dumps(m.get("content", ""))) for m in body.get("messages", [])) // 4
    return {"prompt_tokens": prompt, "completion_tokens": max(1, len(text) // 4),
            "total_tokens": prompt + max(1, len(text) // 4)}


def _handler(state: MockState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"  # one response per connection; a closed socket ends a stream

        def log_message(self, *args):  # quiet
            pass

        def _json(self, status: int, payload: dict, headers: dict | None = None):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _event(self, payload: dict | str):
            line = payload if isinstance(payload, str) else json.dumps(payload)
            self.wfile.write(f"data: {line}\n\n".encode())
            self.wfile.flush()

        def do_GET(self):
            self._json(200, {"object": "list", "data": [{"id": "mock-model", "object": "model"}]})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            with state.lock:
                state.seen.append(Seen(self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                state.in_flight += 1
                state.max_in_flight = max(state.max_in_flight, state.in_flight)
            try:
                if self.path.endswith("/messages"):
                    return self._anthropic(body)
                return self._chat(body)
            finally:
                with state.lock:
                    state.in_flight -= 1

        def _anthropic(self, body: dict):
            text = state.answer
            self._json(200, {
                "id": "msg_mock", "type": "message", "role": "assistant", "model": body.get("model", "claude"),
                "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 50, "output_tokens": max(1, len(text) // 4)},
            })

        def _chat(self, body: dict):
            fault = state.next_fault()
            if state.delay:
                time.sleep(state.delay)
            text = state.answer
            if fault and fault.kind == "status":
                headers = {"Retry-After": fault.retry_after} if fault.retry_after else None
                return self._json(fault.code, {"error": {"message": f"mock {fault.code}", "type": "mock"}}, headers)
            if fault and fault.kind == "no_schema":
                if body.get("response_format"):
                    return self._json(400, {"error": "response_format json_schema is not supported by this model"})
            if fault and fault.kind == "hang":
                time.sleep(fault.seconds)
            if fault and fault.kind == "bad_json":
                text = "Sure! Here is the design language you asked for, in prose rather than JSON."
            created = int(time.time())
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                base = {"id": "chatcmpl-mock", "object": "chat.completion.chunk", "created": created, "model": body.get("model")}
                pieces = [text[i:i + 6] for i in range(0, len(text), 6)] or [""]
                if fault and fault.kind == "truncate":
                    for piece in pieces[:2]:
                        self._event({**base, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
                    return  # the connection closes: no finish_reason, no [DONE]
                self._event({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
                for piece in pieces:
                    self._event({**base, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
                self._event({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                if (body.get("stream_options") or {}).get("include_usage"):
                    self._event({**base, "choices": [], "usage": _usage(body, text)})
                self._event("[DONE]")
                return
            self._json(200, {
                "id": "chatcmpl-mock", "object": "chat.completion", "created": created, "model": body.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": _usage(body, text),
            })

    return Handler


class MockServer:
    def __init__(self):
        self.state = MockState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self.state))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "MockServer":
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    def reset(self):
        with self.state.lock:
            self.state.faults.clear()
            self.state.seen.clear()
            self.state.delay = 0.0
            self.state.max_in_flight = 0
            self.state.answer = '{"name": "Quiet Brutalism"}'
