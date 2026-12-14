"""Phase 2: the reliability layer (retries, breaker, rate limiter, idempotency, warm-up), with
fault injection through a fake clock and the mock HF endpoint."""

from dataclasses import replace
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from worker import llm, reliability, spec
from worker.llm import HFError, Route, structured
from worker.reliability import CircuitOpen

from test_llm import HF, Names, endpoint  # noqa: F401 - endpoint is a fixture

S = replace(HF, llm_max_retries=3, llm_retry_max_wait=30, breaker_failures=3, breaker_cooldown=60)


@pytest.fixture
def clock(monkeypatch):
    """Fake time: sleeping advances it; `sleeps` records every wait."""
    state = {"now": 1000.0, "sleeps": []}

    def sleep(seconds):
        state["sleeps"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(reliability, "_clock", lambda: state["now"])
    monkeypatch.setattr(reliability, "_sleep", sleep)
    return state


def flaky(*outcomes):
    """fn() that raises or returns the given outcomes in turn; `.calls` counts calls."""
    queue = list(outcomes)

    def fn():
        fn.calls += 1
        out = queue.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out

    fn.calls = 0
    return fn


# ---------- classification ----------

def test_transient_errors_are_429_5xx_timeouts_and_connections():
    assert reliability.is_transient(HFError(429, "slow down"))
    assert reliability.is_transient(HFError(503, "loading"))
    assert reliability.is_transient(httpx.ReadTimeout("read"))
    assert reliability.is_transient(httpx.ConnectError("refused"))
    assert not reliability.is_transient(HFError(400, "bad request"))
    assert not reliability.is_transient(HFError(401, "bad key"))
    assert not reliability.is_transient(ValueError("bad json"))
    assert not reliability.is_transient(CircuitOpen("open"))

    class APITimeoutError(Exception):  # how the Groq / Anthropic SDKs name theirs
        pass

    assert reliability.is_transient(APITimeoutError())


def test_retry_after_seconds_and_http_date():
    assert reliability.retry_after(HFError(429, "x", "7")) == 7
    when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
    assert 100 < reliability.retry_after(HFError(429, "x", when)) <= 120
    assert reliability.retry_after(HFError(429, "x")) is None
    assert reliability.retry_after(HFError(429, "x", "soon")) is None

    class SdkError(Exception):  # SDK errors carry the httpx response
        response = httpx.Response(429, headers={"retry-after": "3"})
        status_code = 429

    assert reliability.retry_after(SdkError()) == 3 and reliability.status_of(SdkError()) == 429


def test_backoff_is_jittered_exponential_and_capped():
    for attempt in range(1, 8):
        wait = reliability.backoff(attempt, None, 30)
        assert 0 <= wait <= min(30, 2 ** (attempt - 1))
    assert reliability.backoff(1, 12, 30) == 12  # the server's wait wins
    assert reliability.backoff(1, 99, 30) == 30


# ---------- retries ----------

def test_retries_transient_errors_then_succeeds(clock):
    fn = flaky(HFError(503, "loading"), httpx.ReadTimeout("slow"), "ok")
    assert reliability.call(S, "hf", fn) == "ok"
    assert fn.calls == 3 and len(clock["sleeps"]) == 2


def test_honours_retry_after(clock):
    fn = flaky(HFError(429, "slow down", "7"), "ok")
    assert reliability.call(S, "hf", fn) == "ok"
    assert clock["sleeps"] == [7]


def test_no_retry_on_client_errors_or_bad_output(clock):
    for err in (HFError(400, "bad"), ValueError("not json")):
        fn = flaky(err, "ok")
        with pytest.raises(type(err)):
            reliability.call(S, "hf", fn)
        assert fn.calls == 1
    assert clock["sleeps"] == []


def test_long_retry_after_fails_at_once_for_fallback(clock):
    fn = flaky(HFError(429, "daily quota used up", "3600"), "ok")
    with pytest.raises(HFError):
        reliability.call(S, "hf", fn)
    assert fn.calls == 1 and clock["sleeps"] == []


def test_gives_up_after_max_retries(clock):
    fn = flaky(*[HFError(503, "down")] * 10)
    with pytest.raises(HFError):
        reliability.call(S, "hf", fn)
    assert fn.calls == S.llm_max_retries + 1


# ---------- circuit breaker ----------

def test_breaker_opens_fails_fast_then_probes(clock):
    once = replace(S, llm_max_retries=0)
    for _ in range(3):
        with pytest.raises(HFError):
            reliability.call(once, "hf", flaky(HFError(503, "down")))
    assert reliability.breaker(once, "hf").state == "open"
    untouched = flaky("ok")
    with pytest.raises(CircuitOpen):
        reliability.call(once, "hf", untouched)
    assert untouched.calls == 0
    assert reliability.call(once, "groq", flaky("ok")) == "ok"  # per provider

    clock["now"] += 61  # cooldown over: one probe, and it fails → open again
    assert reliability.breaker(once, "hf").state == "half-open"
    probe = flaky(HFError(503, "still down"), "ok")
    with pytest.raises(HFError):
        reliability.call(S, "hf", probe)  # S allows retries, but a probe gets none
    assert probe.calls == 1 and reliability.breaker(once, "hf").state == "open"

    clock["now"] += 61  # next probe succeeds → closed
    assert reliability.call(once, "hf", flaky("ok")) == "ok"
    assert reliability.breaker(once, "hf").state == "closed"


def test_one_call_counts_once_however_many_retries(clock):
    with pytest.raises(HFError):
        reliability.call(S, "hf", flaky(*[HFError(503, "down")] * 4))
    gate = reliability.breaker(S, "hf")
    assert gate.state == "closed" and gate.count == 1


def test_success_and_non_transient_errors_reset_the_count(clock):
    once = replace(S, llm_max_retries=0)
    for _ in range(2):
        with pytest.raises(HFError):
            reliability.call(once, "hf", flaky(HFError(503, "down")))
    with pytest.raises(ValueError):
        reliability.call(once, "hf", flaky(ValueError("bad json")))  # it answered: it's up
    with pytest.raises(HFError):
        reliability.call(once, "hf", flaky(HFError(503, "down")))
    assert reliability.breaker(once, "hf").state == "closed"


def test_open_hf_circuit_falls_back_to_current_provider(endpoint, monkeypatch, clock):
    gate = reliability.breaker(S, "hf")
    for _ in range(3):
        gate.failure()
    monkeypatch.setattr(llm, "_groq", lambda *a, **k: Names(name="Groq", summary="s"))
    assert structured(S, "naming", "sys", "hi", Names).name == "Groq"
    assert endpoint["requests"] == []  # the open endpoint wasn't called


# ---------- rate limiter ----------

def test_requests_per_minute(clock):
    limited = replace(S, rate_limits={"groq": (2, 0)})
    for _ in range(3):
        reliability.call(limited, "groq", flaky("ok"))
    assert len(clock["sleeps"]) == 1 and clock["sleeps"][0] == pytest.approx(30)  # one request refills in 30 s
    reliability.call(limited, "hf", flaky("ok"))  # other providers unlimited
    assert len(clock["sleeps"]) == 1


def test_tokens_per_minute_and_oversized_requests(clock):
    limited = replace(S, rate_limits={"groq": (0, 8000)})
    reliability.call(limited, "groq", flaky("ok"), tokens=6000)
    reliability.call(limited, "groq", flaky("ok"), tokens=6000)  # needs 4000 more: 30 s
    assert clock["sleeps"] == [pytest.approx(30)]
    reliability.call(limited, "groq", flaky("ok"), tokens=20000)  # above capacity: waits for a full bucket only
    assert sum(clock["sleeps"]) == pytest.approx(90)


def test_rate_limits_from_env(monkeypatch):
    from worker import config

    env = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_SECRET_KEY": "k", "GROQ_RPM": "30", "GROQ_TPM": "8000", "HF_RPM": "60"}
    monkeypatch.setattr(config, "_env", lambda: env)
    loaded = config.load_settings()
    assert loaded.rate_limits == {"groq": (30, 8000), "hf": (60, 0)}
    assert loaded.llm_max_retries == 4 and loaded.breaker_failures == 3


# ---------- idempotency ----------

def test_idempotency_key_stable_per_job_and_request():
    with reliability.job("job-1"):
        a, b = reliability.idempotency_key("hf", "prompt"), reliability.idempotency_key("hf", "prompt")
        other = reliability.idempotency_key("hf", "another prompt")
    with reliability.job("job-2"):
        next_job = reliability.idempotency_key("hf", "prompt")
    assert a == b and a != other and a != next_job
    assert reliability.idempotency_key("x") != reliability.idempotency_key("x")  # no job, no call: fresh


def test_hf_retries_send_the_same_key_and_reasks_a_new_one(monkeypatch, clock):
    keys, replies = [], [(503, "loading"), (200, "not json"), (200, '{"name": "a", "summary": "b"}')]

    def handle(request):
        keys.append(request.headers["idempotency-key"])
        status, payload = replies.pop(0)
        if status >= 400:
            return httpx.Response(status, text=payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": payload}}]})

    monkeypatch.setattr(llm, "_hf_client", httpx.Client(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(llm, "_hf_schema_mode", None)
    with reliability.job("job-1"):
        structured(S, "naming", "sys", "hi", Names, route=Route("hf", "jc/qwen-ft"))
    # 503 → retry with the same key; the bad-JSON re-ask is a new request with its own key.
    assert keys[0] == keys[1] != keys[2]


def test_spec_job_already_saved_is_not_written_twice(monkeypatch):
    class Db:
        def __init__(self, rows):
            self.rows, self.queries = rows, []

        def select(self, table, params):
            self.queries.append(params)
            return self.rows

    db = Db([{"version": 4}])
    monkeypatch.setattr(spec, "load_board", lambda *a, **k: pytest.fail("should stop before loading the board"))
    spec.run_spec_job(S, db, "u", "b", {}, job_id="job-9")
    assert db.queries[0]["sources->>job_id"] == "eq.job-9"


def test_spec_versions_record_their_job(monkeypatch):
    saved = {}
    monkeypatch.setattr(spec, "load_board", lambda *a, **k: type("B", (), {"refs": ["r"]})())
    monkeypatch.setattr(spec, "_with_fallback", lambda s, call: ({}, "m", None, None))
    monkeypatch.setattr(spec, "assemble", lambda board, sections: "# doc")
    monkeypatch.setattr(spec, "with_reference_map", lambda md, board: md)
    monkeypatch.setattr(spec, "save_version", lambda db, u, b, md, kind, sources: saved.update(sources))
    monkeypatch.setattr(spec, "CITE", type("C", (), {"findall": staticmethod(lambda md: [])}))

    class Db:
        def select(self, table, params):
            return []

    spec.run_spec_job(S, Db(), "u", "b", {}, job_id="job-9")
    assert saved["job_id"] == "job-9"


# ---------- warm-up ----------

def _warm(monkeypatch, replies):
    seen = []

    def handle(request):
        seen.append(request)
        out = replies.pop(0)
        if isinstance(out, Exception):
            raise out
        return httpx.Response(out, json={"choices": [{"message": {"content": "p"}}]})

    monkeypatch.setattr(llm, "_hf_client", httpx.Client(transport=httpx.MockTransport(handle)))
    return seen


def test_warm_up_waits_out_a_cold_start(monkeypatch):
    seen = _warm(monkeypatch, [503, httpx.ReadTimeout("loading"), 200])
    now = [0.0]
    sleeps = []
    assert llm.warm_up(S, sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)), clock=lambda: now[0])
    assert len(seen) == 3 and sleeps == [10, 10]
    assert seen[0].read() and b'"max_tokens":1' in seen[0].content.replace(b" ", b"")


def test_warm_up_stops_on_bad_key_and_at_deadline(monkeypatch):
    _warm(monkeypatch, [401])
    assert llm.warm_up(S, sleep=lambda s: None) is False
    _warm(monkeypatch, [503] * 100)
    now = [0.0]
    assert llm.warm_up(replace(S, hf_warmup_seconds=30), sleep=lambda s: now.__setitem__(0, now[0] + s),
                       clock=lambda: now[0]) is False
    assert llm.warm_up(replace(S, hf_api_key=None)) is False  # not configured: nothing to wake
