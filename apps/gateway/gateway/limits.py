"""Per-key rate limits (token buckets) and in-flight counters, held in memory.

They are per process: run one gateway instance (the SQLite file wants that anyway). Daily token
budgets are not here; they are counted in the database and survive restarts.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone


class RateLimiter:
    """`per_minute` requests per key, bursting up to that many. hit(key) → 0 when allowed (and
    counted), else the seconds until one more would be."""

    def __init__(self, per_minute: int, clock=time.monotonic, max_keys: int = 50_000):
        self.per_minute = per_minute
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: dict[str, tuple[float, float]] = {}  # key → (tokens, updated)
        self._lock = threading.Lock()

    def hit(self, key: str) -> float:
        if self.per_minute <= 0:
            return 0.0
        rate = self.per_minute / 60.0
        now = self._clock()
        with self._lock:
            tokens, updated = self._buckets.get(key, (float(self.per_minute), now))
            tokens = min(float(self.per_minute), tokens + (now - updated) * rate)
            if tokens >= 1:
                self._buckets[key] = (tokens - 1, now)
                self._prune(now)
                return 0.0
            self._buckets[key] = (tokens, now)
            return (1 - tokens) / rate

    def _prune(self, now: float) -> None:
        """Drop keys whose bucket has refilled (they'd start full anyway), so a stream of new IPs
        can't grow the dict without end."""
        if len(self._buckets) <= self._max_keys:
            return
        full = 60.0
        for key in [k for k, (_, at) in self._buckets.items() if now - at >= full]:
            del self._buckets[key]


class InFlight:
    def __init__(self, limit: int):
        self.limit = limit
        self._count: dict[int, int] = {}
        self._lock = threading.Lock()

    def acquire(self, key: int) -> bool:
        with self._lock:
            if self.limit > 0 and self._count.get(key, 0) >= self.limit:
                return False
            self._count[key] = self._count.get(key, 0) + 1
            return True

    def release(self, key: int) -> None:
        with self._lock:
            left = self._count.get(key, 0) - 1
            if left > 0:
                self._count[key] = left
            else:
                self._count.pop(key, None)


def utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def next_utc_midnight(now: float) -> datetime:
    today = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return today + timedelta(days=1)


def seconds_to_reset(now: float) -> int:
    return max(1, int(next_utc_midnight(now).timestamp() - now) + 1)
