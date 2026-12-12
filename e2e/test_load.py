"""Load near the rate limits: many worker calls at once through the real gateway.

    uv run --group dev pytest ../../e2e -m load -s      (from apps/worker; -s prints the reports)

1. Client limiter matched to the gateway's (HF_RPM = GATEWAY_USER_RPM): more calls than a minute's
   budget all go to the fine-tuned model, the overflow waits on the client, the gateway hardly
   ever has to say 429.
2. No client limiter: the gateway's 429s + Retry-After hold the endpoint to its limit; every
   call still gets an answer (the model after a wait, or the fallback once retries run out).
3. In-flight cap matched (HF_CONCURRENCY = GATEWAY_USER_CONCURRENCY) with a slow endpoint: the
   endpoint never sees more than the cap at once, and nothing is refused.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import BaseModel

from conftest import run_gateway, worker_settings

pytestmark = pytest.mark.load


class Name(BaseModel):
    name: str


@pytest.fixture(autouse=True)
def real_sleeps(monkeypatch):
    """Retry-After waits are really waited here: the point is to see the limits hold in real time."""
    from worker import reliability

    monkeypatch.setattr(reliability, "_sleep", time.sleep)


def run_calls(settings, count: int, threads: int) -> tuple[list, float]:
    from worker import llm

    def one(n: int):
        started = time.monotonic()
        try:
            result = llm.structured(settings, "naming", "Name this cluster.", f"cluster {n}", Name)
            return ("ok", time.monotonic() - started, result.name)
        except Exception as err:  # noqa: BLE001 - counted, not raised
            return ("error", time.monotonic() - started, str(err)[:120])

    started = time.monotonic()
    with ThreadPoolExecutor(threads) as pool:
        results = list(pool.map(one, range(count)))
    return results, time.monotonic() - started


def pct(values: list[float], p: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))] if values else 0.0


def report(title: str, results: list, elapsed: float, mock, gateway) -> dict:
    from worker import metrics

    latencies = [r[1] for r in results]
    # The gateway's access lines (one per request): {"path", "status", ...}.
    statuses = [line.get("status") for line in gateway.log_lines() if line.get("path") == "/v1/chat/completions"]
    hf = metrics.snapshot()["llm"].get("hf", {})
    summary = {
        "calls": len(results), "errors": sum(r[0] == "error" for r in results),
        "seconds": round(elapsed, 1), "calls_per_sec": round(len(results) / elapsed, 1),
        "latency_p50_s": round(pct(latencies, 50), 2), "latency_p95_s": round(pct(latencies, 95), 2),
        "endpoint_requests": len(mock.state.chats()),
        "fallback_calls": sum(s.path.endswith("/messages") for s in mock.state.seen),
        "gateway_429": statuses.count(429), "hf_retries": hf.get("retries", 0),
        "endpoint_max_in_flight": mock.state.max_in_flight,
    }
    print(f"\n{title}\n" + "\n".join(f"  {k:<24}{v}" for k, v in summary.items()))
    return summary


def test_client_limiter_matched_to_the_gateway(mock, tmp_path):
    with run_gateway(mock.url, tmp_path, GATEWAY_USER_RPM="120") as gw:
        settings = worker_settings(gw.url, gw.signup(), rate_limits={"hf": (120, 0)}, llm_concurrency={"hf": 8})
        results, elapsed = run_calls(settings, 150, threads=12)
        s = report("1. client limiter = gateway limit (120/min), 150 calls", results, elapsed, mock, gw)
    assert s["errors"] == 0
    assert s["fallback_calls"] == 0, "every call went to the fine-tuned model"
    assert s["seconds"] >= 12, "the 30 calls past the minute's budget waited for it to refill (2/s)"
    assert s["gateway_429"] <= 3, "the client kept under the gateway's limit"


def test_gateway_limit_without_a_client_limiter(mock, tmp_path):
    with run_gateway(mock.url, tmp_path, GATEWAY_USER_RPM="60") as gw:
        settings = worker_settings(gw.url, gw.signup(), llm_max_retries=4, llm_concurrency={"hf": 8})
        results, elapsed = run_calls(settings, 90, threads=8)
        s = report("2. no client limiter, gateway 60/min, 90 calls", results, elapsed, mock, gw)
    assert s["errors"] == 0, "every call got an answer"
    assert s["gateway_429"] > 0, "the gateway refused the overflow"
    # The endpoint saw at most the burst (60) plus the refill (1/s) while the test ran.
    assert s["endpoint_requests"] <= 60 + s["seconds"] + 1
    assert s["endpoint_requests"] + s["fallback_calls"] == 90


def test_in_flight_cap_matched_with_a_slow_endpoint(mock, tmp_path):
    mock.state.delay = 0.3
    with run_gateway(mock.url, tmp_path, GATEWAY_USER_CONCURRENCY="3") as gw:
        settings = worker_settings(gw.url, gw.signup(), llm_concurrency={"hf": 3})
        results, elapsed = run_calls(settings, 30, threads=12)
        s = report("3. in-flight cap 3 on both sides, 0.3 s endpoint, 30 calls", results, elapsed, mock, gw)
    assert s["errors"] == 0 and s["fallback_calls"] == 0
    assert s["endpoint_max_in_flight"] <= 3
    assert s["gateway_429"] == 0
    assert s["seconds"] >= 30 * 0.3 / 3 * 0.9, "calls were spread out, not refused"
