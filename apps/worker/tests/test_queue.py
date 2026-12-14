"""Phase 3: the job queue (SQLite + Supabase stores), the worker pool, dead letters, backpressure,
and the per-provider concurrency limit."""

import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from worker import reliability
from worker.jobs import Worker
from worker.queue import (CRASHED, PRIORITY_BACKGROUND, PRIORITY_NORMAL, PRIORITY_USER, QueueFull, SqliteQueue,
                          SupabaseQueue, open_queue)

from test_llm import BASE

S = replace(BASE, max_attempts=3, queue_max_pending=3, worker_concurrency=1)


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def q(tmp_path, clock):
    queue = SqliteQueue(tmp_path / "jobs.db", S, clock=clock)
    yield queue
    queue.close()


def worker(queue, settings=S, handler=None):
    w = Worker(settings, db=None, queue=queue)
    w.analyze = handler or (lambda user_id, reference_id: None)
    return w


# ---------- SQLite store ----------

def test_claims_highest_priority_first_then_oldest(tmp_path, clock):
    q = SqliteQueue(tmp_path / "jobs.db", replace(S, queue_max_pending=10), clock=clock)
    q.enqueue("u", "analyze", reference_id="old-bg", priority=PRIORITY_BACKGROUND)
    clock.advance(seconds=1)
    q.enqueue("u", "analyze", reference_id="capture", priority=PRIORITY_NORMAL)
    clock.advance(seconds=1)
    q.enqueue("u", "spec", board_id="b", priority=PRIORITY_USER)
    clock.advance(seconds=1)
    q.enqueue("u", "analyze", reference_id="capture-2")
    order = []
    while job := q.claim():
        order.append(job["reference_id"] or job["kind"])
        q.finish(job, {"status": "done"})
    assert order == ["spec", "capture", "capture-2", "old-bg"]


def test_jobs_survive_a_restart(tmp_path, clock):
    path = tmp_path / "jobs.db"
    first = SqliteQueue(path, S, clock=clock)
    first.enqueue("u", "cluster", board_id="b", params={"why": "test"}, priority=PRIORITY_USER)
    first.close()
    again = SqliteQueue(path, S, clock=clock)
    job = again.claim()
    assert (job["kind"], job["board_id"], job["params"], job["attempts"]) == ("cluster", "b", {"why": "test"}, 1)
    again.close()


def test_one_open_job_per_target(q):
    assert q.enqueue("u", "cluster", board_id="b") == "queued"
    assert q.enqueue("u", "cluster", board_id="b") == "already-queued"
    job = q.claim()
    assert q.enqueue("u", "cluster", board_id="b") == "already-queued"  # running counts as open
    q.finish(job, {"status": "done"})
    assert q.enqueue("u", "cluster", board_id="b") == "queued"


def test_not_claimed_before_run_after(q, clock):
    q.enqueue("u", "analyze", reference_id="r")
    job = q.claim()
    q.finish(job, {"status": "pending", "run_after": clock.now + timedelta(minutes=2)})
    assert q.claim() is None
    assert q.next_due_at() == clock.now + timedelta(minutes=2)
    clock.advance(minutes=2)
    assert q.claim()["attempts"] == 2


def test_a_reclaimed_job_belongs_to_the_newer_run(q, clock):
    q.enqueue("u", "analyze", reference_id="r")
    first = q.claim()
    clock.advance(minutes=11)  # no heartbeat: runner presumed dead
    second = q.claim()
    assert second["id"] == first["id"] and second["attempts"] == 2
    q.finish(first, {"status": "failed", "error": "late"})  # the old run's outcome is ignored
    assert q.get(first["id"])["status"] == "running"
    q.finish(second, {"status": "done"})
    assert q.get(first["id"])["status"] == "done"


def test_heartbeat_keeps_a_long_job_from_being_reclaimed(q, clock):
    q.enqueue("u", "spec", board_id="b")
    job = q.claim()
    for _ in range(3):
        clock.advance(minutes=8)
        q.touch(job)
    assert q.claim() is None


def test_a_job_that_keeps_killing_the_worker_goes_to_the_dead_letter(q, clock):
    q.enqueue("u", "analyze", reference_id="r")
    for _ in range(S.max_attempts):
        job = q.claim()
        assert job is not None
        clock.advance(minutes=11)  # the runner died each time
    assert q.claim() is None
    dead = q.get(job["id"])
    assert (dead["status"], dead["error"]) == ("failed", CRASHED)


def test_backpressure_refuses_all_but_user_jobs_when_full(q):
    for i in range(S.queue_max_pending):
        q.enqueue("u", "analyze", reference_id=f"r{i}")
    assert not q.accepting() and not q.accepting(PRIORITY_BACKGROUND) and q.accepting(PRIORITY_USER)
    with pytest.raises(QueueFull):
        q.enqueue("u", "analyze", reference_id="more")
    assert q.enqueue("u", "spec", board_id="b", priority=PRIORITY_USER) == "queued"
    q.finish(q.claim(), {"status": "done"})  # the user job ran; queue still at the limit
    q.finish(q.claim(), {"status": "done"})
    assert q.accepting() and q.enqueue("u", "analyze", reference_id="more") == "queued"


def test_retry_puts_a_dead_letter_job_back_with_fresh_attempts(q):
    q.enqueue("u", "analyze", reference_id="r")
    job = q.claim()
    assert q.retry(job["id"]) == "not-failed"
    q.finish(job, {"status": "failed", "error": "boom"})
    assert q.counts()["failed"] == 1 and [j["id"] for j in q.failed()] == [job["id"]]
    assert q.retry(job["id"]) == "queued"
    again = q.claim()
    assert (again["id"], again["attempts"], again["error"]) == (job["id"], 1, None)
    assert q.retry("nope") == "not-found"


def test_retry_when_the_same_work_was_queued_again(q):
    q.enqueue("u", "cluster", board_id="b")
    job = q.claim()
    q.finish(job, {"status": "failed", "error": "boom"})
    q.enqueue("u", "cluster", board_id="b")
    assert q.retry(job["id"]) == "already-queued"
    assert q.get(job["id"])["status"] == "failed"


def test_has_open_and_queued_since(q, clock):
    q.enqueue("u", "analyze", reference_id="a")
    q.enqueue("u", "analyze", reference_id="b")
    assert q.has_open("analyze", ["x", "a"]) and not q.has_open("analyze", ["x"]) and not q.has_open("cluster", ["a"])
    assert not q.has_open("analyze", [])
    q.finish(q.claim(), {"status": "done"})
    q.finish(q.claim(), {"status": "done"})
    assert not q.has_open("analyze", ["a", "b"])
    assert q.queued_since("analyze", (clock.now - timedelta(hours=1)).isoformat()) == {"a", "b"}
    assert q.queued_since("analyze", (clock.now + timedelta(seconds=1)).isoformat()) == set()


def test_parallel_runners_never_share_a_job(tmp_path):
    q = SqliteQueue(tmp_path / "jobs.db", replace(S, queue_max_pending=0))
    for i in range(200):
        q.enqueue("u", "analyze", reference_id=f"r{i}")
    claimed: list[str] = []
    lock = threading.Lock()

    def run():
        while job := q.claim():
            with lock:
                claimed.append(job["id"])
            q.finish(job, {"status": "done"})

    runners = [threading.Thread(target=run) for _ in range(8)]
    for t in runners:
        t.start()
    for t in runners:
        t.join()
    assert len(claimed) == 200 and len(set(claimed)) == 200
    q.close()


def test_open_queue_picks_the_store(tmp_path):
    assert isinstance(open_queue(S, db=object()), SupabaseQueue)
    local = open_queue(replace(S, job_store="sqlite", job_db_path=str(tmp_path / "x" / "jobs.db")))
    assert isinstance(local, SqliteQueue) and (tmp_path / "x" / "jobs.db").exists()
    local.close()


# ---------- worker on the queue ----------

def test_worker_retries_with_backoff_then_dead_letters(q, clock):
    def boom(user_id, reference_id):
        raise RuntimeError("model said no")

    w = worker(q, handler=boom)
    q.enqueue("u", "analyze", reference_id="r")
    for attempt in range(1, S.max_attempts + 1):
        assert w.run_due() == 1
        job = q.failed()[0] if attempt == S.max_attempts else None
        if attempt < S.max_attempts:
            assert q.counts()["pending"] == 1
            clock.now = q.next_due_at()  # backoff: 2, 4, ... minutes (the worker uses the real clock)
    assert job["status"] == "failed" and "model said no" in job["error"] and job["attempts"] == S.max_attempts
    assert w.run_due() == 0  # dead letter: never claimed on its own


def test_deferred_job_keeps_its_attempts(q, clock):
    from worker.jobs import Defer

    def wait(user_id, reference_id):
        raise Defer("not yet", seconds=30)

    q.enqueue("u", "analyze", reference_id="r")
    worker(q, handler=wait).run_due()
    assert q.counts() == {"pending": 1, "running": 0, "failed": 0}
    clock.now = q.next_due_at()
    assert q.claim()["attempts"] == 1  # the deferral gave its attempt back


def test_pool_runs_jobs_in_parallel_and_by_priority(tmp_path):
    settings = replace(S, worker_concurrency=3, queue_max_pending=0)
    q = SqliteQueue(tmp_path / "jobs.db", settings)
    for i in range(6):  # captures: they run beside a clicked job (background work would wait for it)
        q.enqueue("u", "analyze", reference_id=f"bg{i}", priority=PRIORITY_NORMAL)
    q.enqueue("u", "analyze", reference_id="clicked", priority=PRIORITY_USER)
    started: list[str] = []
    in_flight, peak = [0], [0]
    lock = threading.Lock()

    def handler(user_id, reference_id):
        with lock:
            started.append(reference_id)
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
        time.sleep(0.05)
        with lock:
            in_flight[0] -= 1

    assert worker(q, settings, handler).run_due() == 7
    assert started[0] == "clicked" and peak[0] == 3
    q.close()


def test_requeue_fallbacks_stops_when_the_queue_is_full(q):
    class Db:
        def select(self, table, params):
            assert table == "analyses"
            return [{"reference_id": f"r{i}", "user_id": "u"} for i in range(10)]

    w = Worker(replace(S, groq_api_key="k"), db=Db(), queue=q)
    assert w.requeue_fallbacks() == S.queue_max_pending
    assert q.counts()["pending"] == S.queue_max_pending
    assert w.requeue_fallbacks() == 0


# ---------- Supabase store ----------

class FakeSupabase:
    def __init__(self):
        self.inserted, self.updated, self.rows = [], [], {}
        self.conflict = False

    def insert(self, table, row, **kw):
        if self.conflict:
            raise RuntimeError("Supabase POST jobs -> 409 23505")
        self.inserted.append(row)
        return [row]

    def update(self, table, match, values):
        self.updated.append((match, values))

    def select(self, table, params):
        if params.get("id"):
            return self.rows.get(params["id"].removeprefix("eq."), [])
        return []

    def rpc(self, fn, args):
        assert (fn, args) == ("claim_jobs", {"n": 1})
        return []


def test_supabase_queue_sends_priority_and_treats_duplicates_as_queued():
    db = FakeSupabase()
    q = SupabaseQueue(db, S)
    assert q.enqueue("u", "cluster", board_id="b", priority=PRIORITY_USER) == "queued"
    assert db.inserted[0]["priority"] == PRIORITY_USER and db.inserted[0]["params"] == {}
    db.conflict = True
    assert q.enqueue("u", "cluster", board_id="b") == "already-queued"
    assert q.claim() is None


def test_supabase_queue_finishes_only_its_own_run():
    db = FakeSupabase()
    SupabaseQueue(db, S).finish({"id": "j", "attempts": 2}, {"status": "done"})
    match, values = db.updated[0]
    assert match == {"id": "eq.j", "status": "eq.running", "attempts": "eq.2"} and values["status"] == "done"


def test_supabase_queue_retry():
    db = FakeSupabase()
    q = SupabaseQueue(db, S)
    db.rows = {"dead": [{"status": "failed"}], "live": [{"status": "running"}]}
    assert q.retry("missing") == "not-found" and q.retry("live") == "not-failed"
    assert q.retry("dead") == "queued"
    match, values = db.updated[-1]
    assert match == {"id": "eq.dead", "status": "eq.failed"} and (values["status"], values["attempts"]) == ("pending", 0)


# ---------- per-provider concurrency ----------

def test_provider_concurrency_limit():
    settings = replace(S, llm_concurrency={"groq": 2})
    in_flight, peak = [0], [0]
    lock = threading.Lock()

    def call():
        with lock:
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
        time.sleep(0.05)
        with lock:
            in_flight[0] -= 1
        return "ok"

    threads = [threading.Thread(target=reliability.call, args=(settings, "groq", call)) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 2


def test_a_retry_waiting_out_its_backoff_frees_its_slot(monkeypatch):
    import httpx

    settings = replace(S, llm_concurrency={"groq": 1}, llm_max_retries=1)
    slept_holding = []
    monkeypatch.setattr(reliability, "_sleep",
                        lambda s: slept_holding.append(reliability.slots(settings, "groq")._value == 0))
    tries = iter([httpx.ConnectTimeout("slow"), None])

    def flaky():
        err = next(tries)
        if err:
            raise err
        return "ok"

    assert reliability.call(settings, "groq", flaky) == "ok"
    assert slept_holding == [False]
