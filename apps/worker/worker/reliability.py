"""The reliability layer every LLM call goes through: retries, a circuit breaker and a client-side
rate limiter per provider, and the idempotency key of the job being run.

    reliability.call(settings, "groq", lambda: ..., tokens=3000)

- Retries only what may succeed later: 429, 5xx, timeouts, dropped connections. Exponential
  backoff with full jitter; a Retry-After the server sends is honoured, unless it is longer than
  LLM_RETRY_MAX_WAIT (a used-up daily quota): then the error is raised at once, so the caller can
  fall back to the next provider instead of sleeping for hours.
- Circuit breaker per provider: after BREAKER_FAILURES calls in a row fail with such errors it
  opens and calls fail fast (CircuitOpen) for BREAKER_COOLDOWN seconds; then one probe call is let
  through (half-open): success closes it, failure opens it again.
- Token buckets per provider for requests/min and tokens/min (<PROVIDER>_RPM / <PROVIDER>_TPM,
  off by default): a call waits until both buckets have room.
- A concurrency limit per provider (<PROVIDER>_CONCURRENCY, else LLM_CONCURRENCY): at most that
  many requests in flight at once across the worker's job threads. Held only while a request is
  out, not while a retry sleeps.

Module state (breakers, buckets) is per process, like the provider clients in llm.py.
"""

from __future__ import annotations

import contextvars
import email.utils
import hashlib
import logging
import random
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

import httpx

from . import metrics
from .config import Settings

log = logging.getLogger(__name__)
R = TypeVar("R")

BASE_WAIT = 1.0  # seconds before the first retry (before jitter)
_sleep = time.sleep  # tests replace these two
_clock = time.monotonic
_job: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_job", default=None)
_lock = threading.Lock()
_breakers: dict[str, CircuitBreaker] = {}
_buckets: dict[str, tuple[TokenBucket | None, TokenBucket | None]] = {}
_slots: dict[str, threading.BoundedSemaphore | None] = {}


class CircuitOpen(RuntimeError):
    """The provider failed too often just now: not called at all."""


# ---------- error classification ----------

def status_of(err: BaseException) -> int | None:
    """The HTTP status in any provider's error: HFError.status, the Groq / Anthropic SDKs'
    status_code, google-genai's code, or the attached httpx response."""
    for attr in ("status", "status_code", "code"):
        value = getattr(err, attr, None)
        if isinstance(value, int) and 100 <= value < 600:
            return value
    response = getattr(err, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def retry_after(err: BaseException) -> float | None:
    """Seconds the server asked us to wait (Retry-After: seconds or an HTTP date), if it did."""
    value = getattr(err, "retry_after", None)
    if value is None:
        headers = getattr(getattr(err, "response", None), "headers", None)
        try:
            value = headers.get("retry-after") if headers is not None else None
        except Exception:  # noqa: BLE001 - some SDK responses carry no real headers object
            value = None
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        when = email.utils.parsedate_to_datetime(str(value))
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())


def is_transient(err: BaseException) -> bool:
    """Worth retrying: rate limits, server errors, timeouts, connections that failed or dropped."""
    if isinstance(err, CircuitOpen):
        return False
    status = status_of(err)
    if status is not None:
        return status == 429 or status >= 500
    if isinstance(err, (httpx.TimeoutException, httpx.TransportError, TimeoutError, ConnectionError)):
        return True
    # The Groq and Anthropic SDKs wrap transport errors in their own classes (no status).
    return type(err).__name__ in ("APITimeoutError", "APIConnectionError")


def backoff(attempt: int, server_wait: float | None, max_wait: float) -> float:
    """Wait before retry `attempt` (1, 2, ...): what the server asked for, else full jitter over
    BASE_WAIT * 2^(attempt-1), capped at max_wait."""
    if server_wait is not None:
        return min(server_wait, max_wait)
    return random.uniform(0, min(max_wait, BASE_WAIT * 2 ** (attempt - 1)))


# ---------- circuit breaker ----------

class CircuitBreaker:
    def __init__(self, failures: int, cooldown: float):
        self.failures, self.cooldown = failures, cooldown
        self.count = 0
        self.opened_at: float | None = None
        self.probing = False
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if _clock() - self.opened_at >= self.cooldown else "open"

    def allow(self) -> str | None:
        """"call" or "probe" if a call may go out now (in half-open, one probe at a time), else None."""
        with self._lock:
            state = self.state
            if state == "closed":
                return "call"
            if state == "half-open" and not self.probing:
                self.probing = True
                return "probe"
            return None

    def success(self) -> None:
        with self._lock:
            self.count, self.opened_at, self.probing = 0, None, False

    def failure(self) -> None:
        with self._lock:
            self.count += 1
            if self.probing or self.count >= self.failures:
                self.opened_at, self.probing = _clock(), False

    def release(self) -> None:
        """A probe that ended in a non-transient error (bad request, bad JSON): the provider
        answered, so it is up, but this says nothing more: let the next call probe."""
        with self._lock:
            if self.probing:
                self.count, self.opened_at, self.probing = 0, None, False
            else:
                self.count = 0


# ---------- rate limiter ----------

class TokenBucket:
    """`rate` units per minute, holding at most one minute's worth."""

    def __init__(self, per_minute: float):
        self.capacity = float(per_minute)
        self.level = self.capacity
        self.refill = per_minute / 60.0  # units per second
        self.at = _clock()
        self._lock = threading.Lock()

    def _top_up(self) -> None:
        now = _clock()
        self.level = min(self.capacity, self.level + (now - self.at) * self.refill)
        self.at = now

    def wait_time(self, cost: float) -> float:
        """Seconds until `cost` units are available. A cost above the capacity only needs a full
        bucket (and leaves it empty), so one oversized call can't block forever."""
        with self._lock:
            self._top_up()
            need = min(cost, self.capacity)
            return 0.0 if self.level >= need else (need - self.level) / self.refill

    def take(self, cost: float) -> None:
        with self._lock:
            self._top_up()
            self.level -= min(cost, self.capacity)


def acquire(settings: Settings, provider: str, tokens: int) -> float:
    """Waits until the provider's buckets have room for one request of `tokens`, then takes it.
    Returns the seconds waited."""
    requests, token_bucket = _limits(settings, provider)
    waited = 0.0
    while True:
        wait = max(requests.wait_time(1) if requests else 0.0, token_bucket.wait_time(tokens) if token_bucket else 0.0)
        if wait <= 0:
            break
        _sleep(wait)
        waited += wait
    if requests:
        requests.take(1)
    if token_bucket:
        token_bucket.take(tokens)
    if waited:
        log.info("%s: waited %.1fs for the client-side rate limit", provider, waited)
    return waited


def _limits(settings: Settings, provider: str) -> tuple[TokenBucket | None, TokenBucket | None]:
    with _lock:
        if provider not in _buckets:
            rpm, tpm = settings.rate_limits.get(provider, (0, 0))
            _buckets[provider] = (TokenBucket(rpm) if rpm else None, TokenBucket(tpm) if tpm else None)
        return _buckets[provider]


def slots(settings: Settings, provider: str) -> threading.BoundedSemaphore | None:
    """The provider's in-flight limit (None: no limit)."""
    with _lock:
        if provider not in _slots:
            n = settings.llm_concurrency.get(provider, 0)
            _slots[provider] = threading.BoundedSemaphore(n) if n > 0 else None
        return _slots[provider]


@contextmanager
def _in_flight(settings: Settings, provider: str) -> Iterator[None]:
    sem = slots(settings, provider)
    if sem is None:
        yield
        return
    if not sem.acquire(blocking=False):
        log.info("%s: %d calls in flight; waiting for a slot", provider, settings.llm_concurrency.get(provider, 0))
        sem.acquire()
    try:
        yield
    finally:
        sem.release()


def breaker(settings: Settings, provider: str) -> CircuitBreaker:
    with _lock:
        if provider not in _breakers:
            _breakers[provider] = CircuitBreaker(settings.breaker_failures, settings.breaker_cooldown)
        return _breakers[provider]


def reset() -> None:
    """Forget every breaker, bucket and in-flight limit (tests; a settings change)."""
    with _lock:
        _breakers.clear()
        _buckets.clear()
        _slots.clear()


# ---------- the wrapper ----------

def call(settings: Settings, provider: str, fn: Callable[[], R], tokens: int = 0) -> R:
    """Runs fn() for `provider` under its breaker, rate limit and retry policy."""
    if current_job() is None:  # outside a job: one scope per call, so its retries share a key
        with job(f"call-{uuid.uuid4().hex}"):
            return call(settings, provider, fn, tokens)
    gate = breaker(settings, provider)
    admitted = gate.allow()
    if not admitted:
        raise CircuitOpen(f"{provider} is failing; not calling it for up to {gate.cooldown:.0f}s")
    # One call's retries count once: the breaker hears only how the call ended. A half-open probe
    # gets no retries: it only has to tell whether the provider is back.
    attempts = 1 if admitted == "probe" else settings.llm_max_retries + 1
    for attempt in range(1, attempts + 1):
        acquire(settings, provider, tokens)
        try:
            with _in_flight(settings, provider):
                result = fn()
        except Exception as err:
            if not is_transient(err):
                gate.release()
                raise
            asked = retry_after(err)
            if attempt == attempts or (asked is not None and asked > settings.llm_retry_max_wait):
                gate.failure()
                raise
            wait = backoff(attempt, asked, settings.llm_retry_max_wait)
            log.warning("%s: %s; retry %d/%d in %.1fs", provider, _short(err), attempt, attempts - 1, wait)
            metrics.retry()
            _sleep(wait)
            continue
        gate.success()
        return result
    raise AssertionError("unreachable")


def _short(err: BaseException) -> str:
    status = status_of(err)
    text = " ".join(str(err).split())[:160]
    return f"{status} {text}" if status else f"{type(err).__name__} {text}"


# ---------- idempotency ----------

@contextmanager
def job(job_id: str | None) -> Iterator[None]:
    """Marks the job the calls inside belong to, for their idempotency keys."""
    token = _job.set(job_id)
    try:
        yield
    finally:
        _job.reset(token)


def current_job() -> str | None:
    return _job.get()


def idempotency_key(*parts: str) -> str:
    """Same job + same request → same key, on retries and on the job's later attempts, so a
    server (the gateway, Phase 8) can return the first answer instead of making a second one.
    Outside a job (and outside call()), a fresh key every time."""
    scope = current_job() or uuid.uuid4().hex
    digest = hashlib.sha256(scope.encode())
    for part in parts:
        digest.update(b"\0" + part.encode())
    return digest.hexdigest()[:40]
