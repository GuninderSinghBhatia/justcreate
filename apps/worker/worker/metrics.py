"""Metrics for every LLM call and job, kept in memory for this process (no prompt or image content):
latency p50/p95, time to first token, output tokens/sec, error rate, retries, tokens used, and the
response cache's hit rate.

    with metrics.llm_call("hf", model, "spec"):     # llm.structured wraps each provider attempt
        metrics.first_token()                       # a streamed reply's first text
        metrics.usage(input_tokens, output_tokens)  # what the provider reported
    metrics.retry()                                 # reliability.call, before each retry
    metrics.job_done("spec", ok=True, seconds=41.2)
    metrics.snapshot()                              # GET /metrics, the desktop app's metrics page

Sinks get every finished call (the desktop app adds its daily `usage` table this way).
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

log = logging.getLogger(__name__)
WINDOW = 2000  # recent calls / jobs kept for the percentiles
_clock = time.monotonic  # tests replace it


@dataclass
class CallRecord:
    provider: str
    model: str
    task: str
    started: float = field(default_factory=lambda: _clock())
    latency: float | None = None
    ttft: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = False  # the provider reported no usage: counted from the text (~4 chars a token)
    retries: int = 0
    ok: bool | None = None
    error: str | None = None
    finish_reason: str | None = None  # the endpoint's; "length" = cut off at max_tokens

    @property
    def tokens_per_sec(self) -> float | None:
        """Output tokens over generation time (after the first token when that is known)."""
        if not self.output_tokens or self.latency is None:
            return None
        span = self.latency - (self.ttft or 0.0)
        return self.output_tokens / span if span > 0 else None


_current: contextvars.ContextVar[CallRecord | None] = contextvars.ContextVar("llm_call", default=None)
_lock = threading.Lock()
_calls: deque[CallRecord] = deque(maxlen=WINDOW)
_jobs: deque[tuple[str, bool, float]] = deque(maxlen=WINDOW)
_totals: dict[str, dict[str, int]] = {}
_job_totals: dict[str, dict[str, int]] = {}
_fallbacks: dict[str, int] = {}  # task → times the fine-tuned model failed and another model ran
_sinks: list[Callable[[CallRecord], None]] = []
_since = time.time()


@contextmanager
def llm_call(provider: str, model: str, task: str) -> Iterator[CallRecord]:
    record = CallRecord(provider, model, task)
    token = _current.set(record)
    try:
        yield record
        record.ok = True
    except BaseException as err:
        record.ok = False
        status = getattr(err, "status", None) or getattr(err, "status_code", None)
        record.error = f"{status}" if isinstance(status, int) else type(err).__name__
        raise
    finally:
        _current.reset(token)
        record.latency = _clock() - record.started
        _finish(record)


def current() -> CallRecord | None:
    return _current.get()


def first_token() -> None:
    record = _current.get()
    if record is not None and record.ttft is None:
        record.ttft = _clock() - record.started


def usage(input_tokens: int | None, output_tokens: int | None, estimated: bool = False) -> None:
    """Adds what one request used to the current call (a re-asked or retried request adds again:
    those tokens were spent too)."""
    record = _current.get()
    if record is not None:
        record.input_tokens += int(input_tokens or 0)
        record.output_tokens += int(output_tokens or 0)
        record.estimated = record.estimated or estimated


def estimate(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def finish_reason(reason: str | None) -> None:
    record = _current.get()
    if record is not None and reason:
        record.finish_reason = reason


def fallback(task: str, provider: str, error: str = "") -> None:
    """`provider` failed for `task` and the next model in the chain took over (COLOR_FONT_TOOLS.md §18.7)."""
    with _lock:
        _fallbacks[task] = _fallbacks.get(task, 0) + 1
    log.info("llm fallback", extra={"fields": {"task": task, "from": provider, "error": error[:120]}})


def retry() -> None:
    record = _current.get()
    if record is not None:
        record.retries += 1


def _finish(record: CallRecord) -> None:
    with _lock:
        _calls.append(record)
        totals = _totals.setdefault(record.provider, dict.fromkeys(
            ("calls", "errors", "retries", "input_tokens", "output_tokens", "truncated"), 0))
        totals["calls"] += 1
        totals["errors"] += 0 if record.ok else 1
        totals["retries"] += record.retries
        totals["input_tokens"] += record.input_tokens
        totals["output_tokens"] += record.output_tokens
        totals["truncated"] += record.finish_reason == "length"
        sinks = list(_sinks)
    for sink in sinks:
        try:
            sink(record)
        except Exception:  # noqa: BLE001 - metrics must never break a call
            log.warning("metrics sink failed", exc_info=True)
    log.info("llm call", extra={"fields": {
        "provider": record.provider, "model": record.model, "task": record.task, "ok": record.ok,
        "error": record.error, "ms": round((record.latency or 0) * 1000),
        "ttft_ms": round(record.ttft * 1000) if record.ttft is not None else None,
        "input_tokens": record.input_tokens, "output_tokens": record.output_tokens, "retries": record.retries,
        "tokens_per_sec": round(record.tokens_per_sec, 1) if record.tokens_per_sec else None,
        "finish": record.finish_reason}})


def job_done(kind: str, ok: bool, seconds: float) -> None:
    with _lock:
        _jobs.append((kind, ok, seconds))
        totals = _job_totals.setdefault(kind, {"done": 0, "failed": 0})
        totals["done" if ok else "failed"] += 1


def add_sink(sink: Callable[[CallRecord], None]) -> None:
    with _lock:
        _sinks.append(sink)


def reset() -> None:
    global _since
    with _lock:
        _calls.clear()
        _jobs.clear()
        _totals.clear()
        _job_totals.clear()
        _fallbacks.clear()
        _sinks.clear()
        _since = time.time()


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile (p in 0..100)."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * p // 100))  # ceil
    return ordered[int(rank) - 1]


def _ms(value: float | None) -> int | None:
    return round(value * 1000) if value is not None else None


def snapshot() -> dict:
    from . import cache  # cache counts its own hits and misses

    with _lock:
        calls = list(_calls)
        jobs = list(_jobs)
        totals = {k: dict(v) for k, v in _totals.items()}
        job_totals = {k: dict(v) for k, v in _job_totals.items()}
        fallbacks = dict(_fallbacks)
    providers = {}
    for provider, total in totals.items():
        recent = [c for c in calls if c.provider == provider]
        latencies = [c.latency for c in recent if c.ok and c.latency is not None]
        ttfts = [c.ttft for c in recent if c.ttft is not None]
        rates = [r for c in recent if c.ok and (r := c.tokens_per_sec) is not None]
        providers[provider] = {
            **total,
            "error_rate": round(total["errors"] / total["calls"], 4) if total["calls"] else 0.0,
            "latency_ms_p50": _ms(percentile(latencies, 50)), "latency_ms_p95": _ms(percentile(latencies, 95)),
            "ttft_ms_p50": _ms(percentile(ttfts, 50)), "ttft_ms_p95": _ms(percentile(ttfts, 95)),
            "tokens_per_sec_p50": round(percentile(rates, 50), 1) if rates else None,
            "estimated_tokens": any(c.estimated for c in recent),
        }
    by_kind = {}
    for kind, total in job_totals.items():
        seconds = [s for k, ok, s in jobs if k == kind and ok]
        count = total["done"] + total["failed"]
        by_kind[kind] = {**total, "error_rate": round(total["failed"] / count, 4) if count else 0.0,
                         "seconds_p50": percentile(seconds, 50), "seconds_p95": percentile(seconds, 95)}
    hits, misses = cache.stats["hits"], cache.stats["misses"]
    return {
        "since": _since,
        "llm": providers,
        "jobs": by_kind,
        # The fine-tuned model's fallbacks per task, and over its calls (each failed hf call is one).
        "fallbacks": fallbacks,
        "fallback_rate": round(sum(fallbacks.values()) / totals["hf"]["calls"], 4) if totals.get("hf", {}).get("calls") else None,
        "cache": {"hits": hits, "misses": misses, "hit_rate": round(hits / (hits + misses), 4) if hits + misses else None},
        "tokens": {"input": sum(t["input_tokens"] for t in totals.values()),
                   "output": sum(t["output_tokens"] for t in totals.values())},
    }
