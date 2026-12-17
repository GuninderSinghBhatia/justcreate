"""Shared helpers: paths, per-site state, polite HTTP (robots.txt + rate limit), JSONL."""
from __future__ import annotations

import json
import random
import sqlite3
import time
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

USER_AGENT = (
    "Mozilla/5.0 (compatible; JUSTCREATE-dataset-research/0.1; "
    "private learning-only crawler, homepage only, 1 req/s)"
)
ROBOTS_TOKEN = "JUSTCREATE-dataset-research"  # product token matched against robots.txt User-agent lines
MIN_INTERVAL_S = 1.0  # 1 request per second per host, unless robots.txt asks for more
HTTP_TIMEOUT_S = 15


# ---------- JSONL ----------

def read_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------- domains and site lists ----------

def domain_of(url: str) -> str:
    """Host without 'www.', lower-case, IDNA (ASCII) so it is safe as a folder name."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def load_index() -> list[dict]:
    return read_jsonl(DATA / "index.jsonl")


def pilot_domains(n: int = 20, seed: int = 42) -> list[str]:
    """Fixed random sample of the index, stored in data/pilot.txt so every stage uses the same sites."""
    path = DATA / "pilot.txt"
    if path.exists():
        return [d for d in path.read_text(encoding="utf-8").split() if d]
    domains = sorted(row["domain"] for row in load_index())
    pilot = sorted(random.Random(seed).sample(domains, n))
    path.write_text("\n".join(pilot) + "\n", encoding="utf-8")
    return pilot


def select_rows(scope: str) -> list[dict]:
    """scope: 'pilot', 'all', or a comma-separated list of domains."""
    rows = load_index()
    if scope == "all":
        return rows
    wanted = pilot_domains() if scope == "pilot" else [d.strip() for d in scope.split(",") if d.strip()]
    by_domain = {r["domain"]: r for r in rows}
    missing = [d for d in wanted if d not in by_domain]
    if missing:
        raise SystemExit(f"not in index: {missing}")
    return [by_domain[d] for d in wanted]


# ---------- per-site state (data/state.sqlite) ----------

class State:
    """One row per (stage, site): status + detail. Lets every stage skip finished work on rerun."""

    def __init__(self, path: Path | None = None):
        path = path or DATA / "state.sqlite"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)  # several fetch workers may write at once
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS status ("
            " stage TEXT, site TEXT, status TEXT, detail TEXT, updated TEXT,"
            " PRIMARY KEY (stage, site))"
        )
        self.db.commit()

    def get(self, stage: str, site: str) -> str | None:
        row = self.db.execute(
            "SELECT status FROM status WHERE stage=? AND site=?", (stage, site)
        ).fetchone()
        return row[0] if row else None

    def set(self, stage: str, site: str, status: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO status VALUES (?,?,?,?,?)",
            (stage, site, status, detail, datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        self.db.commit()

    def counts(self, stage: str, sites: list[str] | None = None) -> dict[str, int]:
        rows = self.db.execute("SELECT site, status FROM status WHERE stage=?", (stage,)).fetchall()
        wanted = set(sites) if sites is not None else None
        out: dict[str, int] = {}
        for site, status in rows:
            if wanted is None or site in wanted:
                out[status] = out.get(status, 0) + 1
        return out

    def rows(self, stage: str) -> list[tuple[str, str, str]]:
        return self.db.execute(
            "SELECT site, status, detail FROM status WHERE stage=? ORDER BY site", (stage,)
        ).fetchall()


# ---------- polite HTTP ----------

class RateLimiter:
    """Minimum interval between our requests to the same host."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self.last: dict[str, float] = {}
        self.interval: dict[str, float] = {}

    def set_interval(self, host: str, seconds: float) -> None:
        self.interval[host] = max(MIN_INTERVAL_S, seconds)

    def wait(self, host: str) -> None:
        gap = self.interval.get(host, MIN_INTERVAL_S)
        if host in self.last:
            remaining = self.last[host] + gap - self.clock()
            if remaining > 0:
                self.sleep(remaining)
        self.last[host] = self.clock()


class Robots:
    """robots.txt per host. 4xx (except 429) = no rules; 401/403/429 = disallow all;
    unreachable = no rules (the page fetch itself will then report the site as dead)."""

    def __init__(self, session: requests.Session, limiter: RateLimiter):
        self.session, self.limiter = session, limiter
        self.cache: dict[str, tuple[urllib.robotparser.RobotFileParser, str]] = {}

    @staticmethod
    def parse(text: str) -> urllib.robotparser.RobotFileParser:
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(text.splitlines())
        return rp

    def _load(self, url: str) -> tuple[urllib.robotparser.RobotFileParser, str]:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if host in self.cache:
            return self.cache[host]
        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        self.limiter.wait(host)
        try:
            r = self.session.get(robots_url, timeout=10)
            if r.status_code in (401, 403, 429):
                rp, note = self.parse("User-agent: *\nDisallow: /"), f"robots {r.status_code}"
            elif r.status_code >= 400:
                rp, note = self.parse(""), f"robots {r.status_code}"
            else:
                rp, note = self.parse(r.text), "robots ok"
        except requests.RequestException as e:
            rp, note = self.parse(""), f"robots unreachable: {type(e).__name__}"
        delay = rp.crawl_delay(ROBOTS_TOKEN)
        if delay:
            self.limiter.set_interval(host, float(delay))
        self.cache[host] = (rp, note)
        return rp, note

    def allowed(self, url: str) -> tuple[bool, str]:
        rp, note = self._load(url)
        return rp.can_fetch(ROBOTS_TOKEN, url), note


def http_session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
