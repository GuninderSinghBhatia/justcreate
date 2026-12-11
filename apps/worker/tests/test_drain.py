from dataclasses import replace
from datetime import datetime, timedelta, timezone

from worker.jobs import Worker

from test_llm import BASE


class FakeQueue:
    """Jobs as (seconds from now until due); claim() hands out the due ones."""

    def __init__(self, due_in: list[float]):
        self.due_in = due_in
        self.now = 0.0

    def claim(self):
        due = [d for d in self.due_in if d <= self.now]
        if not due:
            return None
        self.due_in.remove(due[0])
        return {"id": "j", "kind": "noop", "attempts": 1}

    def next_due_at(self):
        if not self.due_in:
            return None
        return datetime.now(timezone.utc) + timedelta(seconds=min(self.due_in) - self.now)


def worker(queue: FakeQueue) -> Worker:
    w = Worker(replace(BASE, worker_concurrency=1), db=None, queue=queue)
    w._run = lambda job: None
    return w


def test_drain_runs_due_jobs_and_stops_when_the_queue_is_empty():
    q = FakeQueue([0, 0])
    assert worker(q).drain(sleep=lambda s: None) == 2


def test_drain_waits_for_a_retry_due_soon():
    q = FakeQueue([0, 20])
    slept: list[float] = []

    def sleep(seconds):
        slept.append(seconds)
        q.now += seconds

    assert worker(q).drain(linger=300, poll=5, sleep=sleep) == 2
    assert sum(slept) == 20


def test_drain_leaves_a_far_off_retry_to_the_next_sweep():
    q = FakeQueue([0, 3600])
    assert worker(q).drain(linger=300, sleep=lambda s: (_ for _ in ()).throw(AssertionError("slept"))) == 1
    assert q.due_in == [3600]
