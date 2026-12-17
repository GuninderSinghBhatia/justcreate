"""Stage 3: Tier A cleaner. data/raw/<domain>/ -> data/tierA/<domain>.html, or a drop reason.

Drop reasons (state stage "clean", status "dropped", detail = reason):
  dead | blocked | timeout | fetch_error   site was not fetched in stage 2
  redirect_other_site                      final URL is on a different site
  parked                                   parked / default-server / for-sale / suspended page
  empty_shell                              JS-framework page whose root stayed (nearly) empty
  mostly_media                             little text, mostly images / video / canvas / iframes
  empty_page                               almost no text and no media
  too_large                                over 120 KB after cleaning (and list shortening)

Stripped: analytics and tracking, ads, cookie banners, chat widgets, base64 blobs, source maps,
HTML comments, JSON data blobs, large inline bundles and meta-refresh redirects. CSS: all sheets
are merged into one <style>, and rules that match nothing in the page are removed (checked in an
offline browser). Pages still over 60 KB get long runs of repeated siblings (feed items, table
rows, list items) shortened to the first 10, then the cap is 120 KB.

    python -m src.clean --scope pilot
    python -m src.clean --scope all [--shard i/N] [--redo]
"""
from __future__ import annotations

import argparse
import collections
import json
import re

from bs4 import BeautifulSoup, Comment
from playwright.sync_api import sync_playwright

from src.common import DATA, State, domain_of, select_rows

STAGE = "clean"
SIZE_CAP_BYTES = 120 * 1024
SHORTEN_ABOVE_BYTES = 60 * 1024   # pages above this get repeated runs shortened
KEEP_REPEATS = 10
INLINE_SCRIPT_MAX = 10 * 1024   # larger inline scripts are bundles / hydration data

TRACKERS = re.compile(
    r"google-analytics\.com|googletagmanager\.com|gtag\(|_gaq|ga\(['\"]create|analytics\.js|"
    r"connect\.facebook\.net|facebook\.com/tr|fbq\(|hotjar|mixpanel|segment\.(com|io)|plausible\.io|"
    r"matomo|piwik|clarity\.ms|quantserve|scorecardresearch|doubleclick|adsbygoogle|googlesyndication|"
    r"amazon-adsystem|taboola|outbrain|snap\.licdn\.com|ads-twitter\.com|analytics\.tiktok\.com|pintrk|"
    r"stats\.wp\.com|newrelic|nr-data\.net|sentry|cloudflareinsights|statcounter|mc\.yandex|umami|"
    r"usefathom|heapanalytics|fullstory|hs-scripts|hs-analytics|hsforms|intercom|crisp\.chat|drift\.com|"
    r"tawk\.to|zendesk|zdassets|livechatinc|tidio|cookiebot|onetrust|cookielaw|cookieyes|termly|iubenda|"
    r"usercentrics|quantcast|consentmanager|klaviyo|gstatic\.com/recaptcha|google\.com/recaptcha",
    re.I,
)
BANNER_OR_WIDGET = re.compile(
    r"cookie|consent|gdpr|onetrust|cybot|cookiebot|cc-window|cc-banner|"
    r"intercom|crisp|drift|tawk|zendesk|livechat|tidio|fb-customerchat|hubspot-messages|chat-widget|"
    r"adsbygoogle|ad-slot|ad-container|google_ads|advert",
    re.I,
)
PARKED = re.compile(
    r"website does not exist|domain (name )?(is|may be) for sale|buy this domain|this domain is parked|parked (free|domain)|"
    r"default web site page|defaultwebpage\.cgi|account (has been )?suspended|hugedomains|sedo\.com|"
    r"dan\.com|afternic|godaddy\.com/domainsearch|future home of something quite cool|"
    r"web server is (successfully )?(installed|working)",
    re.I,
)
BASE64_RE = re.compile(r"data:[\w/+.-]*(;[\w-]+=[\w-]+)*;base64,[A-Za-z0-9+/=\s]+", re.I)
SOURCEMAP_RE = re.compile(r"/\*#\s*sourceMappingURL=[^*]*\*/|//[#@]\s*sourceMappingURL=\S+")
MEDIA_TAGS = ["img", "picture", "video", "canvas", "iframe", "object", "embed"]
HINT_RELS = {"preload", "prefetch", "preconnect", "dns-prefetch", "modulepreload"}

# Runs in an offline page: keep only CSS rules whose selector matches something in this DOM.
PRUNE_JS = r"""
(css) => {
  const style = document.createElement('style');
  style.textContent = css;
  (document.head || document.documentElement).appendChild(style);
  const DYNAMIC = /::?(before|after|first-line|first-letter|placeholder|selection|marker|backdrop|file-selector-button|-webkit-[\w-]+|-moz-[\w-]+|-ms-[\w-]+)(\([^)]*\))?|:(hover|focus|focus-within|focus-visible|active|visited|link|target|checked|disabled|enabled|empty|invalid|valid|required|optional|placeholder-shown|any-link|default|indeterminate)/gi;
  const matches = (sel) => {
    const s = sel.replace(DYNAMIC, '').trim();
    if (!s) return true;
    try { return document.querySelector(s) !== null; } catch (e) { return true; }  // unsure: keep
  };
  let total = 0;
  const later = [];   // font-face / keyframes, kept only if referenced
  const walk = (rules) => {
    const kept = [];
    for (const r of rules) {
      total++;
      if (r.type === CSSRule.STYLE_RULE) { if (matches(r.selectorText)) kept.push(r.cssText); }
      else if (r.type === CSSRule.IMPORT_RULE || r.type === CSSRule.CHARSET_RULE) {}
      else if (r.type === CSSRule.FONT_FACE_RULE) {
        later.push({kind: 'font', name: r.style.getPropertyValue('font-family').replace(/["']/g, '').trim(), text: r.cssText});
      } else if (r.type === CSSRule.KEYFRAMES_RULE) {
        later.push({kind: 'keyframes', name: r.name, text: r.cssText});
      } else if (r.cssRules) {   // @media, @supports, @layer, @container ...
        const inner = walk(r.cssRules);
        if (inner.length) kept.push(r.cssText.slice(0, r.cssText.indexOf('{')).trim() + ' {\n' + inner.join('\n') + '\n}');
      } else kept.push(r.cssText);
    }
    return kept;
  };
  const kept = walk(style.sheet.cssRules);
  const body = kept.join('\n');
  const extra = later.filter(x => x.name && body.includes(x.name)).map(x => x.text);
  style.remove();
  return {css: extra.concat(kept).join('\n'), rules_in: total, rules_kept: kept.length + extra.length};
}
"""


# ---------- pure helpers (unit-tested) ----------

def same_site(site_url: str, final_url: str) -> bool:
    """Same host (ignoring www) or one is a subdomain of the other."""
    a, b = domain_of(site_url), domain_of(final_url or site_url)
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def strip_base64(text: str) -> str:
    return BASE64_RE.sub("data:,", text)


def clean_css_text(css: str) -> str:
    return strip_base64(SOURCEMAP_RE.sub("", css))


def clean_html(html: str) -> BeautifulSoup:
    """Remove trackers, ads, banners, widgets, comments, data blobs and all styles (re-added later)."""
    soup = BeautifulSoup(html, "html.parser")
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for tag in soup.find_all("script"):
        src, body = tag.get("src", ""), tag.string or tag.get_text()
        kind = (tag.get("type") or "").lower()
        if (TRACKERS.search(src) or TRACKERS.search(body[:5000]) or "json" in kind
                or (not src and len(body) > INLINE_SCRIPT_MAX)):
            tag.decompose()
        elif body:
            tag.string = SOURCEMAP_RE.sub("", body)
    for tag in soup.find_all(["noscript", "iframe", "img"]):
        if TRACKERS.search(str(tag)[:3000]):
            tag.decompose()
    for tag in soup.find_all(True):
        if tag.decomposed or tag.name in ("html", "body", "head", "main"):
            continue
        marker = " ".join([tag.get("id") or "", " ".join(tag.get("class") or [])])
        if marker.strip() and BANNER_OR_WIDGET.search(marker) and len(tag.get_text(" ", strip=True)) < 3000:
            tag.decompose()
    for tag in soup.find_all(["style"]):
        tag.decompose()
    for tag in soup.find_all("meta"):
        if (tag.get("http-equiv") or "").lower() == "refresh":
            tag.decompose()
    for tag in soup.find_all("link"):
        rel = {r.lower() for r in (tag.get("rel") or [])}
        if "stylesheet" in rel or rel & HINT_RELS:
            tag.decompose()
    for tag in soup.find_all(True):
        for attr, value in list(tag.attrs.items()):
            if isinstance(value, str) and "base64," in value:
                tag[attr] = strip_base64(value)
    return soup


def _signature(tag) -> str:
    classes = " ".join(sorted(re.sub(r"\d+", "#", c) for c in (tag.get("class") or [])))
    return f"{tag.name}.{classes}"


# Inline text elements are never shortened: many of these sites wrap every letter or word in a span.
INLINE_TAGS = {"span", "a", "em", "strong", "b", "i", "u", "s", "br", "wbr", "sup", "sub", "small", "code",
               "mark", "abbr", "font", "label", "kbd", "q", "cite", "time"}


def shorten_repeats(soup: BeautifulSoup, keep: int = KEEP_REPEATS) -> int:
    """Within each parent, keep the first `keep` block-level children of each repeated kind (same tag
    + classes, digits ignored), e.g. feed items, cards, list items, table rows. Inline elements and
    tiny items (letter-by-letter markup) are left alone. Returns how many elements were removed."""
    removed = 0
    for parent in soup.find_all(True):
        if parent.decomposed:
            continue
        seen: dict[str, int] = {}
        for child in [c for c in parent.children if getattr(c, "name", None)]:
            if child.name in INLINE_TAGS or len(child.get_text(strip=True)) <= 2 and not child.find(True):
                continue
            sig = _signature(child)
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] > keep:
                child.decompose()
                removed += 1
    return removed


def visible_text(soup: BeautifulSoup) -> str:
    body = soup.body or soup
    parts = []
    for s in body.find_all(string=True):
        if s.parent and s.parent.name in ("script", "style", "noscript", "template"):
            continue
        parts.append(s)
    return " ".join(" ".join(parts).split())


def content_reason(text_chars: int, media_count: int, js_shell: bool | None) -> str | None:
    """Drop reason based on content, or None to keep."""
    if js_shell and text_chars < 100 and media_count == 0:
        return "empty_shell"
    if media_count and text_chars < 120:
        return "mostly_media"
    if text_chars < 40 and media_count == 0:
        return "empty_page"
    return None


def assemble(soup: BeautifulSoup, css: str, base_url: str) -> str:
    if soup.head is None:
        head = soup.new_tag("head")
        (soup.html or soup).insert(0, head)
    if base_url and soup.head.find("base") is None:
        soup.head.insert(0, soup.new_tag("base", href=base_url))
    style = soup.new_tag("style")
    style.string = "\n" + css + "\n"
    soup.head.append(style)
    return str(soup)


# ---------- per site ----------

def clean_one(page, raw) -> tuple[str, str, dict, str | None]:
    """Clean one data/raw/<domain>/ folder. Returns (status, detail, stats, tier_a_html).
    status: kept | dropped."""
    meta = json.loads((raw / "meta.json").read_text(encoding="utf-8"))
    if meta["status"] != "ok":
        return "dropped", {"error": "fetch_error"}.get(meta["status"], meta["status"]), {}, None
    if not same_site(meta["site_url"], meta.get("final_url")):
        return "dropped", "redirect_other_site", {"final_url": meta.get("final_url")}, None

    html = (raw / "rendered.html").read_text(encoding="utf-8")
    soup = clean_html(html)
    text = visible_text(soup)
    if PARKED.search(f"{meta.get('title') or ''} {text[:3000]}") and len(text) < 3000:
        return "dropped", "parked", {"title": meta.get("title")}, None
    media = sum(len(soup.find_all(t)) for t in MEDIA_TAGS)
    reason = content_reason(len(text), media, meta.get("js_shell"))
    if reason:
        return "dropped", reason, {"text_chars": len(text), "media": media}, None

    css_in = clean_css_text((raw / "styles.css").read_text(encoding="utf-8"))
    base = meta.get("final_url") or meta["site_url"]

    def build() -> tuple[str, dict]:
        page.set_content(str(soup), wait_until="domcontentloaded", timeout=30_000)
        pruned = page.evaluate(PRUNE_JS, css_in)
        html_out = assemble(BeautifulSoup(str(soup), "html.parser"), pruned["css"], base)
        return html_out, pruned

    out, pruned = build()
    shortened = 0
    if len(out.encode("utf-8")) > SHORTEN_ABOVE_BYTES:
        shortened = shorten_repeats(soup)
        if shortened:
            out, pruned = build()
    size = len(out.encode("utf-8"))
    stats = {"bytes": size, "css_in": len(css_in), "css_out": len(pruned["css"]),
             "rules_in": pruned["rules_in"], "rules_kept": pruned["rules_kept"], "text_chars": len(text),
             "shortened": shortened}
    if size > SIZE_CAP_BYTES:
        return "dropped", "too_large", stats, None
    return "kept", f"{size // 1024} KB" + (f", {shortened} repeats cut" if shortened else ""), stats, out


def run(rows: list[dict], redo: bool) -> None:
    state = State()
    todo = [r for r in rows if redo or state.get(STAGE, r["domain"]) is None]
    print(f"{len(rows)} sites selected, {len(rows) - len(todo)} already done, {len(todo)} to clean", flush=True)
    report = DATA / "tierA_report.jsonl"
    with sync_playwright() as p, open(report, "a", encoding="utf-8") as rep:
        browser = p.chromium.launch()
        ctx = browser.new_context(java_script_enabled=False, viewport={"width": 1440, "height": 900})
        ctx.route("**/*", lambda route: route.abort())  # offline: nothing leaves the machine
        page = ctx.new_page()
        for i, r in enumerate(todo, 1):
            dest = DATA / "tierA" / f"{r['domain']}.html"
            try:
                status, detail, stats, out = clean_one(page, DATA / "raw" / r["domain"])
            except Exception as e:  # keep going; record it
                status, detail, stats, out = "error", f"{type(e).__name__}: {str(e).splitlines()[0][:150]}", {}, None
                page.close()
                page = ctx.new_page()
            if out is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(out, encoding="utf-8")
            else:
                dest.unlink(missing_ok=True)
            state.set(STAGE, r["domain"], status, detail)
            rep.write(json.dumps({"domain": r["domain"], "status": status, "detail": detail, **stats}) + "\n")
            if i % 50 == 0 or len(todo) <= 50:
                print(f"[{i}/{len(todo)}] {r['domain']:<40} {status:<8} {detail}", flush=True)
        browser.close()
    print_table(state, [r["domain"] for r in rows])


def print_table(state: State, domains: list[str]) -> None:
    wanted = set(domains)
    rows = [(site, st, det) for site, st, det in state.rows(STAGE) if site in wanted]
    reasons = collections.Counter(det if st != "kept" else "KEPT" for _, st, det in rows)
    print(f"\n{'reason':<22} {'sites':>5}")
    for reason, n in reasons.most_common():
        print(f"{reason:<22} {n:>5}")
    print(f"{'total':<22} {len(rows):>5}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scope", default="pilot", help="pilot | all | comma-separated domains")
    ap.add_argument("--shard", default="0/1", help="i/N: this worker takes every N-th site starting at i")
    ap.add_argument("--redo", action="store_true", help="clean again even if already done")
    args = ap.parse_args()
    i, n = (int(x) for x in args.shard.split("/"))
    run(select_rows(args.scope)[i::n], args.redo)


if __name__ == "__main__":
    main()
