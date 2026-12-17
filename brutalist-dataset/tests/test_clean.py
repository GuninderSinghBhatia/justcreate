import json
import shutil
from pathlib import Path

import pytest

from src.clean import (PARKED, PRUNE_JS, clean_css_text, clean_html, clean_one, content_reason, same_site,
                       shorten_repeats, visible_text)
from bs4 import BeautifulSoup

FIX = Path(__file__).parent / "fixtures" / "raw_clean"


# ---------- pure helpers ----------

def test_same_site():
    assert same_site("http://studio.test", "https://www.studio.test/work")
    assert same_site("http://studio.test", "https://shop.studio.test/")
    assert same_site("http://blog.studio.test", "https://studio.test/")
    assert not same_site("http://studio.test", "https://instagram.com/studio")
    assert not same_site("http://a.cargo.site", "https://b.cargo.site")


def test_content_reason():
    assert content_reason(30, 0, True) == "empty_shell"
    assert content_reason(50, 3, False) == "mostly_media"
    assert content_reason(10, 0, False) == "empty_page"
    assert content_reason(60, 0, False) is None          # short text-only pages are kept (raw-html style)
    assert content_reason(800, 12, False) is None


def test_parked_markers():
    assert PARKED.search("This domain is for sale! Buy this domain today")
    assert PARKED.search("Default Web Site Page")
    assert not PARKED.search("Index of /projects  2019  2020")  # brutalist directory-listing look is fine


def test_clean_html_strips_noise_and_keeps_content():
    soup = clean_html((FIX / "rendered.html").read_text(encoding="utf-8"))
    html = str(soup)
    assert "googletagmanager" not in html and "gtag(" not in html       # analytics
    assert "ld+json" not in html                                          # data blob
    assert "facebook.com/tr" not in html                                  # tracking pixel
    assert "cookie-banner" not in html and "intercom" not in html         # banner + chat widget
    assert "secret build comment" not in html                             # comments
    assert "iVBORw0KGgo" not in html and 'src="data:,"' in html           # base64
    assert "<style" not in html and "stylesheet" not in html and "preconnect" not in html
    assert "classList.add('js')" in html                                  # small, harmless inline JS kept
    text = visible_text(soup)
    assert "STUDIO RAW" in text and "Project two" in text and "Accept" not in text


def test_clean_css_text():
    css = clean_css_text((FIX / "styles.css").read_text(encoding="utf-8"))
    assert "sourceMappingURL" not in css and "base64" not in css


# ---------- CSS pruning + full clean, in an offline browser ----------

@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(java_script_enabled=False)
        ctx.route("**/*", lambda route: route.abort())
        yield ctx.new_page()
        b.close()


def test_prune_keeps_used_rules_only(page):
    soup = clean_html((FIX / "rendered.html").read_text(encoding="utf-8"))
    page.set_content(str(soup))
    out = page.evaluate(PRUNE_JS, clean_css_text((FIX / "styles.css").read_text(encoding="utf-8")))
    css = out["css"]
    for kept in ("h1.title", ".title:hover", "td {", "@media (max-width: 600px)", "Used Grotesk",
                 "@keyframes blink", "a::after"):
        assert kept in css, kept
    for gone in (".never-used-class", "#also-unused", ".unused-in-media", "@media print", "Unused Serif",
                 "unusedspin"):
        assert gone not in css, gone
    assert out["rules_kept"] < out["rules_in"]


def test_clean_one_end_to_end(page, tmp_path):
    raw = tmp_path / "studio.test"
    shutil.copytree(FIX, raw)
    status, detail, stats, out = clean_one(page, raw)
    assert status == "kept", (detail, stats)
    assert out.count("<style>") == 1 and "h1.title" in out and '<base href="https://www.studio.test/"' in out
    assert stats["bytes"] < 60 * 1024


def test_clean_one_drops_redirect_and_unfetched(page, tmp_path):
    raw = tmp_path / "r"
    shutil.copytree(FIX, raw)
    meta = json.loads((raw / "meta.json").read_text())
    (raw / "meta.json").write_text(json.dumps({**meta, "final_url": "https://instagram.com/studio"}))
    assert clean_one(page, raw)[:2] == ("dropped", "redirect_other_site")
    (raw / "meta.json").write_text(json.dumps({**meta, "status": "dead"}))
    assert clean_one(page, raw)[:2] == ("dropped", "dead")
    (raw / "meta.json").write_text(json.dumps({**meta, "status": "error"}))
    assert clean_one(page, raw)[:2] == ("dropped", "fetch_error")


def test_shorten_repeats_keeps_first_ten_of_each_kind():
    items = "".join(f'<article class="post post-{i}"><h2>Post {i}</h2></article>' for i in range(30))
    rows = "".join(f"<tr><td>{i}</td></tr>" for i in range(25))
    soup = BeautifulSoup(f"<main><h1>Feed</h1>{items}<aside>side</aside></main><table>{rows}</table>", "html.parser")
    removed = shorten_repeats(soup)
    assert len(soup.find_all("article")) == 10 and len(soup.find_all("tr")) == 10
    assert removed == 20 + 15
    assert soup.find("h1") and soup.find("aside")          # unique siblings untouched
    assert "Post 9" in soup.get_text() and "Post 10" not in soup.get_text()


def test_meta_refresh_removed():
    soup = clean_html('<html><head><meta http-equiv="refresh" content="0;url=/en"></head><body>x</body></html>')
    assert "refresh" not in str(soup)


def test_shorten_repeats_leaves_letter_spans_and_inline_runs_alone():
    letters = "".join(f'<span class="char">{c}</span>' for c in "KLASSE DIGITALE GRAFIK")
    names = ", ".join(f'<a href="/p{i}">Name {i}</a>' for i in range(30))
    soup = BeautifulSoup(f"<h1>{letters}</h1><p>{names}</p>", "html.parser")
    assert shorten_repeats(soup) == 0
    assert soup.h1.get_text() == "KLASSE DIGITALE GRAFIK" and "Name 29" in soup.p.get_text()


def test_missing_website_marker():
    from src.clean import PARKED
    assert PARKED.search("Website does not exist")
