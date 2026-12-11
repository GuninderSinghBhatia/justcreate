"""Response cache for LLM calls: the same model, prompt and inputs give back the stored answer
instead of a new request (a retried job, an auto re-cluster with the same members, a board whose
references didn't change).

Keyed by sha256(provider + model + task + system + prompt + schema + output allowance + image
digests), stored in a SQLite file (LLM_CACHE_PATH, table `llm_cache`), kept LLM_CACHE_TTL_DAYS.
"Regenerate" bypasses it: inside `fresh(salt)` lookups only find answers stored under that salt
(the job's id, so the job's own retries still reuse what its first attempt got), and new answers
are stored both ways, so the plain entry is refreshed too.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import TypeVar

from PIL import Image
from pydantic import BaseModel, ValidationError

from .config import Settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)
SCHEMA_VERSION = 1
SCHEMA = """
create table if not exists llm_cache (
  key        text primary key,
  provider   text not null,
  model      text not null,
  response   text not null,
  created_at real not null,
  hits       integer not null default 0
);
create index if not exists llm_cache_created_idx on llm_cache (created_at);
"""

_salt: contextvars.ContextVar[str | None] = contextvars.ContextVar("llm_cache_salt", default=None)
_stores: dict[str, Store] = {}
_stores_lock = threading.Lock()
stats = {"hits": 0, "misses": 0}


@contextlib.contextmanager
def fresh(salt: str):
    """Skip stored answers for everything called inside (a user asked for a new version)."""
    token = _salt.set(salt)
    try:
        yield
    finally:
        _salt.reset(token)


def key(provider: str, model: str, task: str, system: str, text: str, schema: type[BaseModel],
        images: list[Image.Image] | None, max_tokens: int | None) -> str:
    digest = hashlib.sha256()
    parts = [provider, model, task, system, text, json.dumps(schema.model_json_schema(), sort_keys=True), str(max_tokens)]
    parts += [image_digest(i) for i in images or []]
    for part in parts:
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")  # separator: ("ab", "c") and ("a", "bc") must not collide
    return digest.hexdigest()


def image_digest(image: Image.Image) -> str:
    return hashlib.sha256(f"{image.mode}:{image.size}:".encode() + image.tobytes()).hexdigest()


def get(settings: Settings, cache_key: str, schema: type[T]) -> T | None:
    store = _store(settings)
    if store is None:
        return None
    salt = _salt.get()
    raw = store.get(_salted(cache_key, salt) if salt else cache_key, settings.llm_cache_ttl_days * 86400)
    if raw is None:
        stats["misses"] += 1
        return None
    try:
        value = schema.model_validate_json(raw)
    except ValidationError:  # stored under an older schema: ask again
        stats["misses"] += 1
        return None
    stats["hits"] += 1
    return value


def put(settings: Settings, cache_key: str, provider: str, model: str, value: BaseModel) -> None:
    store = _store(settings)
    if store is None:
        return
    raw = value.model_dump_json()
    salt = _salt.get()
    try:
        store.put(cache_key, provider, model, raw)
        if salt:
            store.put(_salted(cache_key, salt), provider, model, raw)
    except sqlite3.Error as err:  # a cache that can't write must never fail the call it saved
        log.warning("LLM cache write failed: %s", err)


def _salted(cache_key: str, salt: str) -> str:
    return hashlib.sha256(f"{cache_key}:{salt}".encode()).hexdigest()


def _store(settings: Settings) -> Store | None:
    if not settings.llm_cache_path or settings.llm_cache_ttl_days <= 0:
        return None
    with _stores_lock:
        store = _stores.get(settings.llm_cache_path)
        if store is None:
            try:
                store = _stores[settings.llm_cache_path] = Store(settings.llm_cache_path)
            except sqlite3.Error as err:
                log.warning("LLM cache unavailable (%s): calls go uncached", err)
                return None
        return store


def purge(settings: Settings) -> int:
    """Drops expired entries (run on start-up)."""
    store = _store(settings)
    return store.purge(settings.llm_cache_ttl_days * 86400) if store else 0


def reset() -> None:
    """Tests: close every open store and zero the counters."""
    with _stores_lock:
        for store in _stores.values():
            store.close()
        _stores.clear()
    stats.update(hits=0, misses=0)


class Store:
    """One SQLite connection behind a lock (the worker's runners share it)."""

    def __init__(self, path: str, clock=time.time):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.execute("pragma journal_mode=wal")
        with self._lock:
            if self._db.execute("pragma user_version").fetchone()[0] < 1:
                self._db.executescript(SCHEMA)
            self._db.execute(f"pragma user_version={SCHEMA_VERSION}")

    def get(self, cache_key: str, ttl_seconds: float) -> str | None:
        with self._lock:
            row = self._db.execute("select response, created_at from llm_cache where key=?", (cache_key,)).fetchone()
            if row is None:
                return None
            if self.clock() - row[1] > ttl_seconds:
                self._db.execute("delete from llm_cache where key=?", (cache_key,))
                return None
            self._db.execute("update llm_cache set hits=hits+1 where key=?", (cache_key,))
            return row[0]

    def put(self, cache_key: str, provider: str, model: str, response: str) -> None:
        with self._lock:
            self._db.execute("insert or replace into llm_cache (key, provider, model, response, created_at, hits) "
                             "values (?, ?, ?, ?, ?, 0)", (cache_key, provider, model, response, self.clock()))

    def purge(self, ttl_seconds: float) -> int:
        """Drops expired entries; returns how many."""
        with self._lock:
            return self._db.execute("delete from llm_cache where created_at < ?", (self.clock() - ttl_seconds,)).rowcount

    def close(self) -> None:
        with self._lock:
            self._db.close()
