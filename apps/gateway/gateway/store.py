"""The gateway's SQLite database: users, their API tokens, one-use invite codes, and token usage per
user per UTC day. Usage rows hold counts only, never prompts, images or replies.

One process owns the file (run a single gateway instance); calls are short and serialised by a lock.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import auth

MIGRATIONS = [
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT,
        daily_tokens INTEGER,            -- NULL: GATEWAY_DAILY_TOKENS
        disabled INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    );
    CREATE TABLE tokens (
        hash TEXT PRIMARY KEY,           -- sha256 of the token
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name TEXT,
        created_at REAL NOT NULL,
        last_used_at REAL,
        revoked_at REAL
    );
    CREATE INDEX tokens_user ON tokens(user_id);
    CREATE TABLE invites (
        hash TEXT PRIMARY KEY,
        created_at REAL NOT NULL,
        used_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        used_at REAL
    );
    CREATE TABLE usage (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        day TEXT NOT NULL,               -- UTC, YYYY-MM-DD
        requests INTEGER NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0,
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    );
    CREATE INDEX usage_day ON usage(day);
    """,
]


class Conflict(Exception):
    """The email is taken, or the invite code is unknown or used."""


@dataclass(frozen=True)
class User:
    id: int
    email: str
    daily_tokens: int | None
    disabled: bool


@dataclass(frozen=True)
class Usage:
    requests: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class Store:
    def __init__(self, path: str | Path, clock=time.time):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._clock = clock
        self._db.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise RuntimeError(f"gateway database is schema v{version}, newer than this gateway (v{len(MIGRATIONS)})")
            for number, sql in enumerate(MIGRATIONS[version:], start=version + 1):
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    _run(self._db, sql)
                    self._db.execute(f"PRAGMA user_version = {number}")
                    self._db.execute("COMMIT")
                except Exception:
                    self._db.execute("ROLLBACK")
                    raise

    # ---------- users ----------

    def create_user(self, email: str, password_hash: str | None, invite: str | None = None) -> User:
        """With `invite`, the code is used up in the same transaction (two sign-ups can't share one)."""
        now = self._clock()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if self._db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                    raise Conflict("email")
                if invite is not None:
                    row = self._db.execute("SELECT used_at FROM invites WHERE hash = ?", (auth.digest(invite),)).fetchone()
                    if row is None or row["used_at"] is not None:
                        raise Conflict("invite")
                user_id = self._db.execute("INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                                           (email, password_hash, now)).lastrowid
                if invite is not None:
                    self._db.execute("UPDATE invites SET used_by = ?, used_at = ? WHERE hash = ?", (user_id, now, auth.digest(invite)))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return User(user_id, email, None, False)

    def user_by_email(self, email: str) -> tuple[User, str | None] | None:
        row = self._one("SELECT * FROM users WHERE email = ?", (email,))
        return (_user(row), row["password_hash"]) if row else None

    def set_password(self, user_id: int, password_hash: str) -> None:
        self._exec("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))

    def set_budget(self, user_id: int, daily_tokens: int | None) -> None:
        self._exec("UPDATE users SET daily_tokens = ? WHERE id = ?", (daily_tokens, user_id))

    def set_disabled(self, user_id: int, disabled: bool) -> None:
        self._exec("UPDATE users SET disabled = ? WHERE id = ?", (int(disabled), user_id))
        if disabled:
            self._exec("UPDATE tokens SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL", (self._clock(), user_id))

    def users(self, day: str) -> list[tuple[User, Usage]]:
        rows = self._all("""SELECT u.*, COALESCE(g.requests, 0) AS requests, COALESCE(g.errors, 0) AS errors,
                                   COALESCE(g.prompt_tokens, 0) AS prompt_tokens, COALESCE(g.completion_tokens, 0) AS completion_tokens
                            FROM users u LEFT JOIN usage g ON g.user_id = u.id AND g.day = ? ORDER BY u.id""", (day,))
        return [(_user(r), Usage(r["requests"], r["errors"], r["prompt_tokens"], r["completion_tokens"])) for r in rows]

    # ---------- tokens ----------

    def issue_token(self, user_id: int, name: str | None = None) -> str:
        token = auth.new_token()
        self._exec("INSERT INTO tokens (hash, user_id, name, created_at) VALUES (?, ?, ?, ?)",
                   (auth.digest(token), user_id, (name or "")[:100] or None, self._clock()))
        return token

    def user_for_token(self, token: str) -> User | None:
        """The token's user, or None for an unknown or revoked token. Disabled users are returned
        (the caller answers 403, not 401)."""
        if not token.startswith(auth.TOKEN_PREFIX) or len(token) > 200:
            return None
        key = auth.digest(token)
        row = self._one("""SELECT u.*, t.last_used_at FROM tokens t JOIN users u ON u.id = t.user_id
                           WHERE t.hash = ? AND t.revoked_at IS NULL""", (key,))
        if row is None:
            return None
        now = self._clock()
        if (row["last_used_at"] or 0) < now - 60:  # once a minute is plenty
            self._exec("UPDATE tokens SET last_used_at = ? WHERE hash = ?", (now, key))
        return _user(row)

    def revoke_token(self, token: str) -> bool:
        cur = self._exec("UPDATE tokens SET revoked_at = ? WHERE hash = ? AND revoked_at IS NULL", (self._clock(), auth.digest(token)))
        return cur.rowcount > 0

    # ---------- invites ----------

    def create_invites(self, count: int) -> list[str]:
        codes = [auth.new_invite() for _ in range(count)]
        with self._lock:
            self._db.executemany("INSERT INTO invites (hash, created_at) VALUES (?, ?)",
                                 [(auth.digest(c), self._clock()) for c in codes])
        return codes

    # ---------- usage ----------

    def usage(self, user_id: int, day: str) -> Usage:
        row = self._one("SELECT requests, errors, prompt_tokens, completion_tokens FROM usage WHERE user_id = ? AND day = ?", (user_id, day))
        return Usage(*row) if row else Usage()

    def total_tokens(self, day: str) -> int:
        row = self._one("SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) FROM usage WHERE day = ?", (day,))
        return row[0]

    def record(self, user_id: int, day: str, prompt_tokens: int = 0, completion_tokens: int = 0, error: bool = False) -> None:
        self._exec("""INSERT INTO usage (user_id, day, requests, errors, prompt_tokens, completion_tokens) VALUES (?, ?, 1, ?, ?, ?)
                      ON CONFLICT (user_id, day) DO UPDATE SET requests = requests + 1, errors = errors + excluded.errors,
                        prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                        completion_tokens = completion_tokens + excluded.completion_tokens""",
                   (user_id, day, int(error), max(0, prompt_tokens), max(0, completion_tokens)))

    def close(self) -> None:
        self._db.close()

    # ---------- helpers ----------

    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, args)

    def _one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()


def _run(db: sqlite3.Connection, script: str) -> None:
    """executescript would COMMIT the open transaction; run the statements one by one instead."""
    for statement in script.split(";"):
        if statement.strip():
            db.execute(statement)


def _user(row: sqlite3.Row) -> User:
    return User(row["id"], row["email"], row["daily_tokens"], bool(row["disabled"]))
