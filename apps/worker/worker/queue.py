"""The job queue: where jobs wait, who runs them next, and what happens when they keep failing.

    queue = open_queue(settings, db)     # JOB_STORE=supabase (default) or sqlite
    queue.enqueue(user_id, "cluster", board_id=..., priority=PRIORITY_USER)
    job = queue.claim()                  # highest priority first, then oldest

Two stores with the same behaviour:
- SupabaseQueue: the `jobs` table + `claim_jobs()` (migration 0009), which the web app writes to.
- SqliteQueue: a local file (JOB_DB_PATH, default ~/JustCreate/jobs.db) for the desktop app. WAL
  mode, one transaction per claim, so jobs survive a restart and two runners never share one.

Job kinds: `analyze` (the spec's analyze_image), `cluster` (groups + names: name_clusters) and
`spec` (write_spec).

Priorities: PRIORITY_USER (a button the user clicked) runs before PRIORITY_NORMAL (a capture)
before PRIORITY_BACKGROUND (automatic re-clusters, re-analysis of fallback-tagged references).

Dead letter: a job that used all its attempts is `failed` and is never claimed again on its own;
`retry()` puts it back (attempts reset). A job whose runner keeps dying (status stays `running`)
is failed the same way once it has used its attempts.

Backpressure: once QUEUE_MAX_PENDING jobs are waiting, enqueue() refuses everything below
PRIORITY_USER (QueueFull), so background work and intake pause while what the user asked for
still gets in.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .config import Settings

PRIORITY_BACKGROUND = 0
PRIORITY_NORMAL = 5
PRIORITY_USER = 10
STALE_AFTER = timedelta(minutes=10)  # a running job quiet this long lost its runner (heartbeat: 2 min)
CRASHED = "The job stopped the worker too many times"
OPEN = ("pending", "running")


class QueueFull(RuntimeError):
    """Too many jobs waiting: only PRIORITY_USER jobs are taken until the queue drains."""


class JobQueue(Protocol):
    def claim(self) -> dict | None: ...
    def touch(self, job: dict) -> None: ...
    def finish(self, job: dict, values: dict) -> None: ...
    def progress(self, job: dict, partial: str) -> None: ...
    def enqueue(self, user_id: str, kind: str, *, reference_id: str | None = None, board_id: str | None = None,
                params: dict | None = None, priority: int = PRIORITY_NORMAL) -> str: ...
    def accepting(self, priority: int = PRIORITY_NORMAL) -> bool: ...
    def counts(self) -> dict[str, int]: ...
    def next_due_at(self) -> datetime | None: ...
    def has_open(self, kind: str, reference_ids: list[str]) -> bool: ...
    def queued_since(self, kind: str, since: str) -> set[str]: ...
    def failed(self, limit: int = 50) -> list[dict]: ...
    def retry(self, job_id: str) -> str: ...


def open_queue(settings: Settings, db: Any = None) -> JobQueue:
    if settings.job_store == "sqlite":
        return SqliteQueue(settings.job_db_path, settings)
    return SupabaseQueue(db, settings)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(value: datetime | str) -> str:
    """One text form for every stored time (UTC, microseconds), so SQLite compares them as text."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


# ---------- Supabase ----------

class SupabaseQueue:
    def __init__(self, db: Any, settings: Settings):
        self.db = db
        self.max_pending = settings.queue_max_pending

    def claim(self) -> dict | None:
        # One at a time: a claimed job that waits behind others would look abandoned to claim_jobs.
        jobs = self.db.rpc("claim_jobs", {"n": 1})
        return jobs[0] if jobs else None

    def _match(self, job: dict) -> dict[str, str]:
        # Only while the row is still this run's: a reclaimed job belongs to the newer run.
        return {"id": f"eq.{job['id']}", "status": "eq.running", "attempts": f"eq.{job['attempts']}"}

    def touch(self, job: dict) -> None:
        self.db.update("jobs", self._match(job), {"updated_at": _ts(_now())})

    def progress(self, job: dict, partial: str) -> None:
        """The output so far (a design.md being written), for the page to show. Counts as a heartbeat."""
        self.finish(job, {"partial": partial})

    def finish(self, job: dict, values: dict) -> None:
        self.db.update("jobs", self._match(job), {**values, "updated_at": _ts(_now())})

    def enqueue(self, user_id, kind, *, reference_id=None, board_id=None, params=None, priority=PRIORITY_NORMAL) -> str:
        if not self.accepting(priority):
            raise QueueFull(f"{self.max_pending}+ jobs waiting")
        try:
            self.db.insert("jobs", {"user_id": user_id, "kind": kind, "reference_id": reference_id,
                                    "board_id": board_id, "params": params or {}, "priority": priority})
        except RuntimeError as err:
            if "23505" not in str(err):
                raise
            return "already-queued"  # an open job of this kind for this target exists
        return "queued"

    def accepting(self, priority: int = PRIORITY_NORMAL) -> bool:
        if priority >= PRIORITY_USER or not self.max_pending:
            return True
        waiting = self.db.select("jobs", {"status": "eq.pending", "select": "id", "limit": str(self.max_pending)})
        return len(waiting) < self.max_pending

    def counts(self) -> dict[str, int]:
        out = {}
        for status in ("pending", "running", "failed"):
            out[status] = len(self.db.select("jobs", {"status": f"eq.{status}", "select": "id"}))
        return out

    def next_due_at(self) -> datetime | None:
        rows = self.db.select("jobs", {"status": "eq.pending", "select": "run_after", "order": "run_after.asc", "limit": "1"})
        return datetime.fromisoformat(rows[0]["run_after"]) if rows else None

    def has_open(self, kind: str, reference_ids: list[str]) -> bool:
        from .db import in_list

        return bool(reference_ids) and bool(self.db.select("jobs", {
            "kind": f"eq.{kind}", "status": "in.(pending,running)", "reference_id": in_list(reference_ids),
            "select": "id", "limit": "1"}))

    def queued_since(self, kind: str, since: str) -> set[str]:
        """References with a `kind` job created since `since` (any status)."""
        rows = self.db.select("jobs", {"kind": f"eq.{kind}", "created_at": f"gte.{since}", "select": "reference_id"})
        return {r["reference_id"] for r in rows if r["reference_id"]}

    def failed(self, limit: int = 50) -> list[dict]:
        return self.db.select("jobs", {"status": "eq.failed", "select": "id,kind,user_id,reference_id,board_id,attempts,error,updated_at",
                                       "order": "updated_at.desc", "limit": str(limit)})

    def retry(self, job_id: str) -> str:
        rows = self.db.select("jobs", {"id": f"eq.{job_id}", "select": "status", "limit": "1"})
        if not rows:
            return "not-found"
        if rows[0]["status"] != "failed":
            return "not-failed"
        try:
            self.db.update("jobs", {"id": f"eq.{job_id}", "status": "eq.failed"},
                           {"status": "pending", "attempts": 0, "error": None, "run_after": _ts(_now()), "updated_at": _ts(_now())})
        except RuntimeError as err:
            if "23505" not in str(err):
                raise
            return "already-queued"  # the same work was queued again meanwhile
        return "queued"


# ---------- SQLite ----------

SCHEMA_VERSION = 3  # v3: the design kind (one image's DESIGN.md)
SCHEMA = """
create table if not exists jobs (
  id           text primary key,
  user_id      text not null,
  kind         text not null check (kind in ('analyze', 'embed', 'cluster', 'spec', 'design')),
  reference_id text,
  board_id     text,
  params       text not null default '{}',
  priority     integer not null default 5,
  status       text not null default 'pending' check (status in ('pending', 'running', 'done', 'failed')),
  attempts     integer not null default 0,
  error        text,
  partial      text,
  run_after    text not null,
  created_at   text not null,
  updated_at   text not null
);
create index if not exists jobs_claim_idx on jobs (status, priority desc, created_at);
create unique index if not exists jobs_open_reference_uniq on jobs (kind, reference_id)
  where status in ('pending', 'running') and reference_id is not null;
create unique index if not exists jobs_open_board_uniq on jobs (kind, board_id)
  where status in ('pending', 'running') and board_id is not null;
"""


class SqliteQueue:
    """Thread-safe (one connection, one lock); a second process on the same file is safe too:
    claims run in BEGIN IMMEDIATE transactions."""

    def __init__(self, path: str | Path, settings: Settings, clock=_now):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.max_pending = settings.queue_max_pending
        self.max_attempts = settings.max_attempts
        self.clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("pragma journal_mode=wal")
        self._db.execute("pragma busy_timeout=30000")
        self._migrate()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _migrate(self) -> None:
        with self._lock:
            version = self._db.execute("pragma user_version").fetchone()[0]
            if version < 1:
                self._db.executescript(SCHEMA)
            else:
                if version < 2:  # v2: `partial` (a design.md being written)
                    self._db.execute("alter table jobs add column partial text")
                if version < 3:  # v3: the `design` kind; SQLite can't change a check, so the table is rebuilt
                    self._db.executescript(
                        "begin immediate;"
                        "alter table jobs rename to jobs_v2;"
                        "drop index if exists jobs_claim_idx; drop index if exists jobs_open_reference_uniq;"
                        "drop index if exists jobs_open_board_uniq;"
                        + SCHEMA +
                        "insert into jobs select id, user_id, kind, reference_id, board_id, params, priority, status,"
                        " attempts, error, partial, run_after, created_at, updated_at from jobs_v2;"
                        "drop table jobs_v2; commit;")
            self._db.execute(f"pragma user_version={SCHEMA_VERSION}")

    def _row(self, row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        job = dict(row)
        job["params"] = json.loads(job["params"] or "{}")
        return job

    def claim(self) -> dict | None:
        now = self.clock()
        stale = _ts(now - STALE_AFTER)
        with self._lock:
            self._db.execute("begin immediate")
            try:
                # Crash loop: still `running`, runner gone, attempts used up → dead letter.
                self._db.execute(
                    "update jobs set status='failed', error=?, updated_at=? "
                    "where status='running' and updated_at < ? and attempts >= ?",
                    (CRASHED, _ts(now), stale, self.max_attempts))
                # Pre-emption (Part 4 §25): while a job the user clicked runs or is due, background
                # work (re-clusters, re-analysis) isn't started, so it has the CPU and the model to itself.
                user_busy = self._db.execute(
                    "select 1 from jobs where priority >= ? and ((status='running' and updated_at >= ?) "
                    "or (status='pending' and run_after <= ?)) limit 1",
                    (PRIORITY_USER, stale, _ts(now))).fetchone() is not None
                floor = PRIORITY_BACKGROUND + 1 if user_busy else PRIORITY_BACKGROUND
                row = self._db.execute(
                    "select id from jobs where ((status='pending' and run_after <= ?) "
                    "or (status='running' and updated_at < ?)) and priority >= ? "
                    "order by priority desc, created_at limit 1", (_ts(now), stale, floor)).fetchone()
                job = None
                if row:
                    job = self._row(self._db.execute(
                        "update jobs set status='running', attempts=attempts+1, updated_at=? where id=? returning *",
                        (_ts(now), row["id"])).fetchone())
                self._db.execute("commit")
            except BaseException:
                self._db.execute("rollback")
                raise
        return job

    def touch(self, job: dict) -> None:
        self.finish(job, {})

    def progress(self, job: dict, partial: str) -> None:
        self.finish(job, {"partial": partial})

    def finish(self, job: dict, values: dict) -> None:
        values = {**values, "updated_at": self.clock()}
        cols, args = [], []
        for key, value in values.items():
            if key not in ("status", "attempts", "error", "partial", "run_after", "updated_at"):
                raise ValueError(f"not a job field: {key}")
            cols.append(f"{key}=?")
            args.append(_ts(value) if key in ("run_after", "updated_at") else value)
        with self._lock:
            self._db.execute(f"update jobs set {', '.join(cols)} where id=? and status='running' and attempts=?",
                             (*args, job["id"], job["attempts"]))

    def enqueue(self, user_id, kind, *, reference_id=None, board_id=None, params=None, priority=PRIORITY_NORMAL) -> str:
        if not self.accepting(priority):
            raise QueueFull(f"{self.max_pending}+ jobs waiting")
        now = _ts(self.clock())
        try:
            with self._lock:
                self._db.execute(
                    "insert into jobs (id, user_id, kind, reference_id, board_id, params, priority, run_after, created_at, updated_at) "
                    "values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), user_id, kind, reference_id, board_id, json.dumps(params or {}), priority, now, now, now))
        except sqlite3.IntegrityError as err:
            if "UNIQUE" not in str(err):
                raise
            return "already-queued"
        return "queued"

    def accepting(self, priority: int = PRIORITY_NORMAL) -> bool:
        if priority >= PRIORITY_USER or not self.max_pending:
            return True
        return self.counts()["pending"] < self.max_pending

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._db.execute("select status, count(*) n from jobs where status != 'done' group by status").fetchall()
        return {"pending": 0, "running": 0, "failed": 0, **{r["status"]: r["n"] for r in rows}}

    def next_due_at(self) -> datetime | None:
        with self._lock:
            row = self._db.execute("select min(run_after) t from jobs where status='pending'").fetchone()
        return datetime.fromisoformat(row["t"]) if row and row["t"] else None

    def has_open(self, kind: str, reference_ids: list[str]) -> bool:
        if not reference_ids:
            return False
        marks = ",".join("?" * len(reference_ids))
        with self._lock:
            return self._db.execute(
                f"select 1 from jobs where kind=? and status in ('pending','running') and reference_id in ({marks}) limit 1",
                (kind, *reference_ids)).fetchone() is not None

    def queued_since(self, kind: str, since: str) -> set[str]:
        with self._lock:
            rows = self._db.execute("select reference_id from jobs where kind=? and created_at >= ? and reference_id is not null",
                                    (kind, _ts(since))).fetchall()
        return {r["reference_id"] for r in rows}

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            return self._row(self._db.execute("select * from jobs where id=?", (job_id,)).fetchone())

    def failed(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._db.execute("select * from jobs where status='failed' order by updated_at desc limit ?", (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def recent(self, limit: int = 30) -> list[dict]:
        """Open and failed jobs, then the latest finished ones: for the job panel."""
        with self._lock:
            rows = self._db.execute(
                "select * from jobs order by case status when 'running' then 0 when 'pending' then 1 "
                "when 'failed' then 2 else 3 end, updated_at desc limit ?", (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def retry(self, job_id: str) -> str:
        job = self.get(job_id)
        if not job:
            return "not-found"
        if job["status"] != "failed":
            return "not-failed"
        now = _ts(self.clock())
        try:
            with self._lock:
                self._db.execute("update jobs set status='pending', attempts=0, error=null, run_after=?, updated_at=? "
                                 "where id=? and status='failed'", (now, now, job_id))
        except sqlite3.IntegrityError:
            return "already-queued"
        return "queued"
