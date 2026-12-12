"""The API contract: the parts of the OpenAI chat completions shape that the worker (worker/llm.py)
and the gateway (apps/gateway) read and send. Each check returns a list of problems (empty = OK),
so a failing test names every broken field at once.

The same checks run against the mock endpoint, against the real gateway in front of it, and (when
E2E_LIVE_* is set) against a real Hugging Face endpoint or a deployed gateway: if the endpoint's
shape ever drifts, test_contract.py says which field.
"""

from __future__ import annotations

import json
from email.utils import parsedate_to_datetime


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def check_usage(usage, where: str) -> list[str]:
    """Optional, but if present the token counts must be non-negative ints (metrics, budgets)."""
    if usage is None:
        return []
    if not isinstance(usage, dict):
        return [f"{where}: usage is {type(usage).__name__}, not an object"]
    return [f"{where}: usage.{k} = {usage.get(k)!r}" for k in ("prompt_tokens", "completion_tokens")
            if k in usage and not _is_int(usage[k])]


def check_completion(reply) -> list[str]:
    """A non-streamed reply: choices[0].message.content (str), choices[0].finish_reason, usage."""
    if not isinstance(reply, dict):
        return [f"reply is {type(reply).__name__}, not an object"]
    choices = reply.get("choices")
    if not isinstance(choices, list) or not choices:
        return ["choices missing or empty"]
    problems = []
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        problems.append("choices[0].message.content missing or not a string")
    if not isinstance(first, dict) or "finish_reason" not in first:
        problems.append("choices[0].finish_reason missing")
    return problems + check_usage(reply.get("usage"), "reply")


def parse_sse(text: str) -> tuple[list[dict], bool, list[str]]:
    """(chunks, ended with [DONE], problems) from an event stream's text."""
    chunks, done, problems = [], False, []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if done:
            problems.append("data after [DONE]")
        if data == "[DONE]":
            done = True
            continue
        try:
            chunks.append(json.loads(data))
        except ValueError:
            problems.append(f"a data line isn't JSON: {data[:80]}")
    return chunks, done, problems


def check_stream(text: str) -> list[str]:
    """`data: {chunk}` lines with choices[0].delta.content, a finish_reason, then `data: [DONE]`.
    A chunk may carry only `usage` (choices empty) when stream_options.include_usage was sent."""
    chunks, done, problems = parse_sse(text)
    if not chunks:
        return problems + ["no chunks"]
    finish = None
    content = ""
    for n, chunk in enumerate(chunks):
        if chunk.get("error"):
            problems.append(f"chunk {n} is an error: {str(chunk['error'])[:120]}")
            continue
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            problems.append(f"chunk {n}: choices missing")
            continue
        problems += check_usage(chunk.get("usage"), f"chunk {n}")
        if not choices:
            continue
        delta = choices[0].get("delta")
        if not isinstance(delta, dict):
            problems.append(f"chunk {n}: choices[0].delta missing")
            continue
        if delta.get("content") is not None and not isinstance(delta["content"], str):
            problems.append(f"chunk {n}: delta.content not a string")
        content += delta.get("content") or ""
        finish = choices[0].get("finish_reason") or finish
    if not done and not finish:
        problems.append("stream ended without a finish_reason or [DONE]")
    if not content:
        problems.append("stream carried no content")
    return problems


def check_retry_after(value: str | None) -> list[str]:
    """429 / 503 should say when to come back: seconds or an HTTP date (reliability.retry_after)."""
    if value is None:
        return ["no Retry-After header"]
    if value.strip().isdigit():
        return []
    try:
        parsedate_to_datetime(value)
        return []
    except (TypeError, ValueError):
        return [f"Retry-After {value!r} is neither seconds nor an HTTP date"]


def check_request(body: dict, headers: dict[str, str], *, model: str | None = None, key: str | None = None) -> list[str]:
    """What arrives at the endpoint: the request worker/llm.py builds, as the gateway forwards it."""
    problems = []
    if model is not None and body.get("model") != model:
        problems.append(f"model {body.get('model')!r}, expected {model!r}")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or any(
            not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant") for m in messages):
        problems.append("messages missing or malformed")
    if "max_tokens" in body and not _is_int(body["max_tokens"]):
        problems.append(f"max_tokens {body['max_tokens']!r}")
    fmt = body.get("response_format")
    if fmt is not None:
        schema = (fmt.get("json_schema") or {}) if isinstance(fmt, dict) else {}
        if fmt.get("type") != "json_schema" or not schema.get("name") or not isinstance(schema.get("schema"), dict):
            problems.append(f"response_format malformed: {json.dumps(fmt)[:120]}")
    if body.get("stream") and not (body.get("stream_options") or {}).get("include_usage"):
        problems.append("streamed request without stream_options.include_usage (usage would go uncounted)")
    auth = headers.get("authorization", "")
    if key is not None and auth != f"Bearer {key}":
        problems.append("Authorization is not the expected key")
    return problems
