"""Stage 2: fetch each site's homepage with Playwright (Chromium).

Per site, into data/raw/<domain>/:
  rendered.html      DOM after JavaScript ran
  styles.css         every stylesheet (linked, @import-ed, inline, CSSOM-injected), in cascade order
  desktop_1440.jpg   full-page screenshot, 1440 px wide
  mobile_390.jpg     full-page screenshot, 390 px wide (same page load, viewport resized)
  thumbnail.jpg      only when the site could not be fetched (copy of the index thumbnail)
  meta.json          final URL, status, redirects, page weight, fonts, framework/shell signals

Status per site in data/state.sqlite (stage "fetch"): ok | dead | blocked | timeout | error.
One host at a time; robots.txt honoured; at least 1 s between our requests to a host.

    python -m src.fetch_site --scope pilot
    python -m src.fetch_site --scope all
    python -m src.fetch_site --scope pilot --retry-errors     # redo sites whose status is error/timeout
    python -m src.fetch_site --scope all --shard 0/3          # worker 1 of 3 (run 0/3, 1/3, 2/3 side by side)

Several workers each take a disjoint share of the sites, so no host is visited by two workers.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from playwright.sync_api import Browser, Error as PWError, TimeoutError as PWTimeout, sync_playwright

from src.common import (DATA, USER_AGENT, RateLimiter, Robots, State, http_session, now_iso,
                        select_rows)

STAGE = "fetch"
PAGE_TIMEOUT_MS = 15_000          # load + network idle, total
SHOT_TIMEOUT_MS = 30_000
MAX_SHOT_HEIGHT = 16_000          # px; very long pages are clipped
DESKTOP = (1440, 900)
MOBILE = (390, 844)
JPEG_QUALITY = 85

DEAD_NET_ERRORS = (
    "ERR_NAME_NOT_RESOLVED", "ERR_NAME_RESOLUTION_FAILED", "ERR_CONNECTION_REFUSED",
    "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_TIMED_OUT",
    "ERR_ADDRESS_UNREACHABLE", "ERR_EMPTY_RESPONSE", "ERR_TIMED_OUT", "ERR_SSL_PROTOCOL_ERROR",
    "ERR_SSL_VERSION_OR_CIPHER_MISMATCH", "ERR_TOO_MANY_REDIRECTS", "ERR_INVALID_RESPONSE",
)
# Bot-challenge pages. Title markers are matched against <title>; HTML markers only appear on
# challenge pages (not the challenge-platform script Cloudflare injects into normal pages).
CHALLENGE_TITLES = ("just a moment...", "attention required! | cloudflare", "ddos-guard", "access denied",
                    "one moment, please...")
CHALLENGE_HTML = ("_cf_chl_opt", "cf-chl-widget", "please verify you are a human",
                  "please wait while your request is being verified")

# Runs in the page: collects styles, fonts and framework signals.
COLLECT_JS = r"""
() => {
  const sheets = [];
  const walk = (sheet, media) => {
    if (sheet.disabled) return;
    let rules = null;
    try { rules = sheet.cssRules; } catch (e) { rules = null; }
    const m = media || (sheet.media ? sheet.media.mediaText : '');
    if (rules === null) { sheets.push({href: sheet.href, text: null, media: m}); return; }
    const own = [];
    for (const r of rules) {
      if (r instanceof CSSImportRule) {
        if (r.styleSheet) walk(r.styleSheet, r.media ? r.media.mediaText : '');
        else own.push(r.cssText);
        continue;
      }
      own.push(r.cssText);
    }
    sheets.push({href: sheet.href, text: own.join('\n'), media: m});
  };
  for (const s of document.styleSheets) walk(s, '');
  for (const s of (document.adoptedStyleSheets || [])) walk(s, '');

  const families = {};
  let n = 0;
  // Read childNodes through the prototype: a form field named "childNodes" shadows el.childNodes.
  const kids = Object.getOwnPropertyDescriptor(Node.prototype, 'childNodes').get;
  for (const el of document.querySelectorAll('body, body *')) {
    if (++n > 5000) break;
    const hasText = Array.prototype.some.call(kids.call(el), c => c.nodeType === 3 && c.textContent.trim());
    if (!hasText) continue;
    const ff = getComputedStyle(el).fontFamily;
    families[ff] = (families[ff] || 0) + 1;
  }
  const loaded = [...new Set([...document.fonts]
    .filter(f => f.status === 'loaded').map(f => f.family.replace(/["']/g, '')))];

  const fw = [];
  const root = document.querySelector('#root, #app, #__next, #___gatsby');
  if (window.__NEXT_DATA__ || document.getElementById('__next')) fw.push('next');
  if (window.__NUXT__ || document.getElementById('__nuxt')) fw.push('nuxt');
  if (document.getElementById('___gatsby')) fw.push('gatsby');
  if (window.React || document.querySelector('[data-reactroot],[data-reactid]') ||
      (root && Object.keys(root).some(k => k.startsWith('__react') || k === '_reactRootContainer'))) fw.push('react');
  if (window.Vue || window.__VUE__ || document.querySelector('[data-v-app],[data-server-rendered]')) fw.push('vue');
  if (window.angular || document.querySelector('[ng-version],[ng-app]')) fw.push('angular');
  if (document.querySelector('[class*="svelte-"]')) fw.push('svelte');
  if (window.jQuery) fw.push('jquery');
  const gen = document.querySelector('meta[name="generator"]');

  return {
    sheets,
    font_families: Object.entries(families).sort((a, b) => b[1] - a[1]).slice(0, 10),
    webfonts_loaded: loaded,
    frameworks: fw,
    generator: gen ? gen.content : null,
    title: document.title,
    rendered_text_chars: document.body ? document.body.innerText.trim().length : 0,
    page_height: Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0),
  };
}
"""

URL_RE = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""")


# ---------- pure helpers (unit-tested) ----------

def absolutize_css_urls(css: str, base: str) -> str:
    def fix(m: re.Match) -> str:
        u = m.group(2).strip()
        if u.startswith(("data:", "#", "http://", "https://", "//")) or not base:
            return m.group(0)
        return f'url("{urljoin(base, u)}")'
    return URL_RE.sub(fix, css)


def build_styles_css(sheets: list[dict], captured: dict[str, str], page_url: str) -> tuple[str, int]:
    """Join sheets in cascade order. Cross-origin sheets (unreadable via CSSOM) come from the
    captured network responses. Returns (css, number of sheets whose text was unavailable)."""
    parts, missing = [], 0
    for s in sheets:
        href, text = s.get("href"), s.get("text")
        if text is None:
            text = captured.get(href or "")
        if text is None:
            missing += 1
            parts.append(f"/* unavailable: {href} */")
            continue
        text = absolutize_css_urls(text, href or page_url)
        media = (s.get("media") or "").strip()
        label = href or "inline <style>"
        if media and media != "all":
            text = f"@media {media} {{\n{text}\n}}"
        parts.append(f"/* ---- {label} ---- */\n{text}")
    return "\n\n".join(parts) + "\n", missing


def classify_nav_error(message: str) -> tuple[str, str]:
    code = re.search(r"net::(ERR_[A-Z_]+)", message)
    if code:
        name = code.group(1)
        if name in DEAD_NET_ERRORS or name.startswith("ERR_CERT_"):
            return "dead", name
        return "error", name
    if "Timeout" in message:
        return "timeout", "no DOMContentLoaded within 15 s"
    return "error", message.splitlines()[0][:200]


def classify_response(http_status: int | None, title: str, html: str) -> tuple[str, str]:
    t, h = (title or "").strip().lower(), html.lower()
    if any(t.startswith(m) for m in CHALLENGE_TITLES) or any(m in h for m in CHALLENGE_HTML):
        return "blocked", "bot challenge"
    if http_status is None:
        return "ok", "no main response (served from cache or JS navigation)"
    if http_status in (401, 403, 429):
        return "blocked", f"http {http_status}"
    if http_status in (404, 410) or http_status >= 500:
        return "dead", f"http {http_status}"
    return "ok", f"http {http_status}"


SHELL_FRAMEWORKS = {"next", "nuxt", "gatsby", "react", "vue", "angular", "svelte"}


def is_js_shell(initial_text_chars: int | None, rendered_text_chars: int, frameworks: list[str]) -> bool | None:
    """True when the server HTML carries almost no text and JavaScript builds the page.
    None when the server HTML is unknown (e.g. the page navigated away by script)."""
    if initial_text_chars is None:
        return None
    if initial_text_chars >= 200:
        return False
    return bool(SHELL_FRAMEWORKS & set(frameworks)) or rendered_text_chars > initial_text_chars + 200


def visible_text_chars(html: str) -> int:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "head"]):
        tag.decompose()
    return len(" ".join(soup.get_text(" ", strip=True).split()))


# ---------- fetching ----------

def screenshot(page, path: Path, width: int) -> int:
    height = page.evaluate("Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)")
    kwargs = dict(path=str(path), type="jpeg", quality=JPEG_QUALITY, timeout=SHOT_TIMEOUT_MS,
                  animations="disabled", full_page=True)
    if height > MAX_SHOT_HEIGHT:
        kwargs["clip"] = {"x": 0, "y": 0, "width": width, "height": MAX_SHOT_HEIGHT}
    page.screenshot(**kwargs)
    return int(height)


def fetch_one(browser: Browser, robots: Robots, limiter: RateLimiter, row: dict, out: Path) -> dict:
    """Fetch one site into `out`. Never raises for site-level problems; returns meta with 'status'."""
    url = row["site_url"]
    meta: dict = {"domain": row["domain"], "site_url": url, "fetched_at": now_iso()}
    out.mkdir(parents=True, exist_ok=True)

    allowed, robots_note = robots.allowed(url)
    meta["robots"] = robots_note
    if not allowed:
        meta.update(status="blocked", detail="robots.txt disallows")
        return meta

    host = urlsplit(url).hostname or ""
    limiter.wait(host)
    ctx = browser.new_context(user_agent=USER_AGENT, viewport={"width": DESKTOP[0], "height": DESKTOP[1]},
                              ignore_https_errors=True, service_workers="block", locale="en-US")
    page = ctx.new_page()
    finished, failed, css_responses = [], [], []
    page.on("requestfinished", lambda req: finished.append(req))
    page.on("requestfailed", lambda req: failed.append(req))
    page.on("response", lambda resp: css_responses.append(resp) if resp.request.resource_type == "stylesheet" else None)
    started = time.monotonic()
    try:
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        except (PWTimeout, PWError) as e:
            status, detail = classify_nav_error(str(e))
            meta.update(status=status, detail=detail)
            return meta

        remaining = PAGE_TIMEOUT_MS - int((time.monotonic() - started) * 1000)
        meta["network_idle"] = False
        if remaining > 0:
            try:
                page.wait_for_load_state("networkidle", timeout=remaining)
                meta["network_idle"] = True
            except PWTimeout:
                pass
        meta["load_ms"] = int((time.monotonic() - started) * 1000)

        chain = []
        if resp is not None:
            req = resp.request
            while req is not None:
                chain.append(req.url)
                req = req.redirected_from
            chain.reverse()
        initial_html = ""
        if resp is not None:
            try:
                initial_html = resp.text()
            except PWError:
                pass

        info = page.evaluate(COLLECT_JS)
        rendered = page.content()
        status, detail = classify_response(resp.status if resp else None, info["title"], rendered)
        meta.update(
            status=status, detail=detail,
            http_status=resp.status if resp else None,
            final_url=page.url,
            redirects=chain,
            title=info["title"],
            frameworks=info["frameworks"],
            generator=info["generator"],
            initial_text_chars=visible_text_chars(initial_html) if initial_html else None,
            rendered_text_chars=info["rendered_text_chars"],
            font_families=info["font_families"],
            webfonts_loaded=info["webfonts_loaded"],
        )
        meta["js_shell"] = is_js_shell(meta["initial_text_chars"], info["rendered_text_chars"], info["frameworks"])
        if status != "ok":
            return meta  # dead/blocked page (404, challenge, ...): the index thumbnail is its only screenshot

        (out / "rendered.html").write_text(rendered, encoding="utf-8")
        captured = {}
        for r in css_responses:
            try:
                text = r.text()
            except PWError:
                continue
            req = r.request  # map the final URL and every pre-redirect URL (sheet.href is the original)
            captured[r.url] = text
            while req is not None:
                captured[req.url] = text
                req = req.redirected_from
        css, missing = build_styles_css(info["sheets"], captured, page.url)
        (out / "styles.css").write_text(css, encoding="utf-8")
        meta["stylesheets"] = len(info["sheets"])
        meta["stylesheets_unavailable"] = missing

        shots = {}
        meta["page_height_1440"] = screenshot(page, out / "desktop_1440.jpg", DESKTOP[0])
        shots["desktop_1440"] = "desktop_1440.jpg"
        page.set_viewport_size({"width": MOBILE[0], "height": MOBILE[1]})
        page.wait_for_timeout(1000)  # let media queries / resize handlers settle
        meta["page_height_390"] = screenshot(page, out / "mobile_390.jpg", MOBILE[0])
        shots["mobile_390"] = "mobile_390.jpg"
        meta["screenshots"] = shots

        weight, n = 0, 0
        for req in finished:
            try:
                s = req.sizes()
                weight += max(0, s["responseBodySize"]) + max(0, s["responseHeadersSize"])
                n += 1
            except PWError:
                pass
        meta["page_weight_bytes"] = weight
        meta["requests"] = n
        meta["failed_requests"] = len(failed)
        meta["rendered_html_bytes"] = len(rendered.encode("utf-8"))
        return meta
    except (PWTimeout, PWError) as e:
        # Problem after the page loaded (e.g. screenshot of a huge page): keep what we have.
        meta.update(status="error", detail=f"after load: {str(e).splitlines()[0][:200]}")
        return meta
    finally:
        ctx.close()


def keep_thumbnail(row: dict, out: Path, meta: dict) -> None:
    thumb = DATA / "thumbs" / f"{row['domain']}.jpg"
    if thumb.exists():
        shutil.copyfile(thumb, out / "thumbnail.jpg")
        meta["screenshots"] = {"thumbnail": "thumbnail.jpg"}
    else:
        meta["screenshots"] = {}
        meta["note"] = "no thumbnail downloaded yet (run index_scraper for this scope)"


def run(rows: list[dict], retry_errors: bool) -> None:
    state, session, limiter = State(), http_session(), RateLimiter()
    robots = Robots(session, limiter)
    todo = []
    for r in rows:
        prev = state.get(STAGE, r["domain"])
        if prev is None or (retry_errors and prev in ("error", "timeout")):
            todo.append(r)
    print(f"{len(rows)} sites selected, {len(rows) - len(todo)} already done, {len(todo)} to fetch")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for i, row in enumerate(todo, 1):
            out = DATA / "raw" / row["domain"]
            out.mkdir(parents=True, exist_ok=True)
            t0 = time.monotonic()
            try:
                meta = fetch_one(browser, robots, limiter, row, out)
            except Exception as e:  # e.g. the browser crashed: record it, relaunch, keep going
                meta = {"domain": row["domain"], "site_url": row["site_url"], "fetched_at": now_iso(),
                        "status": "error", "detail": f"crash: {type(e).__name__}: {str(e).splitlines()[0][:150]}"}
                if not browser.is_connected():
                    browser = p.chromium.launch()
            if meta["status"] != "ok":
                keep_thumbnail(row, out, meta)
            (out / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
            state.set(STAGE, row["domain"], meta["status"], meta.get("detail", ""))
            print(f"[{i}/{len(todo)}] {row['domain']:<40} {meta['status']:<8} {meta.get('detail', '')}"
                  f"  ({time.monotonic() - t0:.1f}s)", flush=True)
        browser.close()
    domains = [r["domain"] for r in rows]
    print("\nstatus counts:", dict(sorted(state.counts(STAGE, domains).items())))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scope", default="pilot", help="pilot | all | comma-separated domains")
    ap.add_argument("--retry-errors", action="store_true", help="refetch sites whose status is error or timeout")
    ap.add_argument("--shard", default="0/1", help="i/N: this worker takes every N-th site starting at i")
    args = ap.parse_args()
    i, n = (int(x) for x in args.shard.split("/"))
    if not 0 <= i < n:
        raise SystemExit("--shard must be i/N with 0 <= i < N")
    run(select_rows(args.scope)[i::n], args.retry_errors)


if __name__ == "__main__":
    main()
