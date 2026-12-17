"""Stage 1: scrape the brutalistwebsites.com index into data/index.jsonl,
then download thumbnails (data/thumbs/) and interview/detail pages (data/details/).

    python -m src.index_scraper                 # index + pilot thumbnails/details
    python -m src.index_scraper --scope all     # index + every thumbnail/detail page
"""
from __future__ import annotations

import argparse
import json
import random
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup

from src.common import DATA, RateLimiter, Robots, State, domain_of, http_session, select_rows, write_jsonl, pilot_domains

INDEX_URL = "https://brutalistwebsites.com/"
INDEX_HOST = "brutalistwebsites.com"


def to_https(url: str) -> str:
    """Index-site assets are linked as http://; ask for https directly to skip a redirect hop."""
    parts = urlsplit(url)
    if (parts.hostname or "").removeprefix("www.") == INDEX_HOST and parts.scheme == "http":
        return urlunsplit(("https",) + tuple(parts)[1:])
    return url


def parse_index(html: str) -> tuple[list[dict], list[dict]]:
    """Return (rows deduped by domain, dropped duplicates). First occurrence of a domain wins."""
    soup = BeautifulSoup(html, "html.parser")
    rows: list[dict] = []
    dropped: list[dict] = []
    seen: set[str] = set()
    for box in soup.select("div.box"):
        link = box.select_one(".screenshot a[href]")
        img = box.select_one(".screenshot img[src]")
        if link is None or img is None:
            continue  # intro text box / empty spacer box
        site_url = link["href"].strip()
        domain = domain_of(site_url)
        if not domain:
            continue

        label, detail_url = "", None
        p = box.find("p")
        if p is not None:
            for a in p.find_all("a", href=True):
                if domain_of(a["href"]) == INDEX_HOST and detail_url is None:
                    detail_url = to_https(a["href"].strip())
                    a.decompose()  # drop the "Interview" link text from the label
            label = " ".join(p.get_text(" ", strip=True).split())

        row = {
            "site_url": site_url,
            "domain": domain,
            "label": label,
            "thumbnail_url": to_https(img["src"].strip()),
            "detail_page_url": detail_url,
        }
        if domain in seen:
            dropped.append(row)
            continue
        seen.add(domain)
        rows.append(row)
    return rows, dropped


def fetch_index(session, robots: Robots, limiter: RateLimiter) -> str:
    ok, note = robots.allowed(INDEX_URL)
    if not ok:
        raise SystemExit(f"robots.txt disallows {INDEX_URL} ({note})")
    limiter.wait(INDEX_HOST)
    r = session.get(INDEX_URL, timeout=30)
    r.raise_for_status()
    return r.content.decode("utf-8", errors="replace")  # page is UTF-8 but sends no charset


def download(session, robots, limiter, state: State, stage: str, domain: str, url: str, dest) -> str:
    """Polite single GET with resumability. Returns the status written to state."""
    prev = state.get(stage, domain)
    if prev == "missing" or (prev == "ok" and dest.exists()):
        return "skipped"
    ok, note = robots.allowed(url)
    if not ok:
        state.set(stage, domain, "blocked", note)
        return "blocked"
    limiter.wait(urlsplit(url).hostname or "")
    try:
        r = session.get(url, timeout=15)
    except Exception as e:  # network errors are recorded, not fatal
        state.set(stage, domain, "error", type(e).__name__)
        return "error"
    if r.status_code == 404:
        state.set(stage, domain, "missing", "404")
        return "missing"
    if r.status_code != 200 or not r.content:
        state.set(stage, domain, "error", f"http {r.status_code}")
        return "error"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(r.content)
    state.set(stage, domain, "ok", f"{len(r.content)} bytes")
    return "ok"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scope", default="pilot", help="pilot | all | comma-separated domains (for thumbnails/details)")
    ap.add_argument("--refresh", action="store_true", help="re-download the index page even if cached")
    args = ap.parse_args()

    session, limiter = http_session(), RateLimiter()
    robots, state = Robots(session, limiter), State()

    source = DATA / "index_source.html"
    if args.refresh or not source.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        source.write_text(fetch_index(session, robots, limiter), encoding="utf-8")
    rows, dropped = parse_index(source.read_text(encoding="utf-8"))
    write_jsonl(DATA / "index.jsonl", rows)
    write_jsonl(DATA / "index_duplicates.jsonl", dropped)
    pilot = pilot_domains()

    print(f"index rows: {len(rows)} (dropped {len(dropped)} duplicate-domain entries)")
    print(f"with detail page: {sum(1 for r in rows if r['detail_page_url'])}")
    print(f"pilot: {len(pilot)} sites -> data/pilot.txt")
    print("10 random rows:")
    for r in random.Random(7).sample(rows, 10):
        print("  " + json.dumps(r, ensure_ascii=False))

    targets = select_rows(args.scope)
    print(f"\ndownloading thumbnails + detail pages for {len(targets)} sites "
          f"(robots.txt crawl-delay for {INDEX_HOST}: {limiter.interval.get(INDEX_HOST, 1.0):.0f}s)")
    tally: dict[str, int] = {}
    for i, r in enumerate(targets, 1):
        s = download(session, robots, limiter, state, "thumb", r["domain"], r["thumbnail_url"],
                     DATA / "thumbs" / f"{r['domain']}.jpg")
        tally[f"thumb:{s}"] = tally.get(f"thumb:{s}", 0) + 1
        if r["detail_page_url"]:
            s = download(session, robots, limiter, state, "detail", r["domain"], r["detail_page_url"],
                         DATA / "details" / f"{r['domain']}.html")
            tally[f"detail:{s}"] = tally.get(f"detail:{s}", 0) + 1
        if i % 50 == 0:
            print(f"  {i}/{len(targets)} {tally}", flush=True)
    print(f"done: {tally}")


if __name__ == "__main__":
    main()
