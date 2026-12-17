import functools
import http.server
import json
import threading
from pathlib import Path

import pytest

from src.common import RateLimiter, Robots, http_session
from src.fetch_site import (absolutize_css_urls, build_styles_css, classify_nav_error,
                            classify_response, fetch_one, is_js_shell, visible_text_chars)

SITE = Path(__file__).parent / "fixtures" / "site"


# ---------- pure helpers ----------

def test_classify_nav_error():
    assert classify_nav_error("page.goto: net::ERR_NAME_NOT_RESOLVED at http://x") == ("dead", "ERR_NAME_NOT_RESOLVED")
    assert classify_nav_error("net::ERR_CERT_DATE_INVALID at https://x")[0] == "dead"
    assert classify_nav_error("page.goto: Timeout 15000ms exceeded.")[0] == "timeout"
    assert classify_nav_error("net::ERR_ABORTED at http://x") == ("error", "ERR_ABORTED")


def test_classify_response():
    assert classify_response(200, "Home", "<html></html>") == ("ok", "http 200")
    assert classify_response(404, "Not found", "") == ("dead", "http 404")
    assert classify_response(503, "x", "") == ("dead", "http 503")
    assert classify_response(403, "Forbidden", "") == ("blocked", "http 403")
    assert classify_response(403, "Just a moment...", "") == ("blocked", "bot challenge")
    assert classify_response(200, "x", "<script>window._cf_chl_opt={}</script>")[0] == "blocked"
    assert classify_response(200, "One moment, please...",
                             "Please wait while your request is being verified...") == ("blocked", "bot challenge")


def test_normal_pages_with_captcha_or_cloudflare_script_are_not_blocked():
    html = ('<script src="https://www.google.com/recaptcha/api.js"></script>'
            '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>')
    assert classify_response(200, "Studio", html)[0] == "ok"


def test_absolutize_css_urls():
    css = 'a{background:url(img/a.png)} b{background:url("data:image/png;base64,xx")} c{src:url(//cdn.x/f.woff)}'
    out = absolutize_css_urls(css, "https://site.com/css/main.css")
    assert 'url("https://site.com/css/img/a.png")' in out
    assert "data:image/png" in out and "url(//cdn.x/f.woff)" in out


def test_build_styles_css_uses_captured_text_for_cross_origin_and_wraps_media():
    sheets = [
        {"href": "https://cdn.x/a.css", "text": None, "media": ""},
        {"href": None, "text": "h1{color:red}", "media": "print"},
        {"href": "https://cdn.x/missing.css", "text": None, "media": ""},
    ]
    css, missing = build_styles_css(sheets, {"https://cdn.x/a.css": ".a{b:c}"}, "https://site.com/")
    assert ".a{b:c}" in css and "@media print {\nh1{color:red}\n}" in css
    assert missing == 1 and "unavailable: https://cdn.x/missing.css" in css


def test_visible_text_chars_ignores_scripts_and_styles():
    assert visible_text_chars("<html><head><title>T</title><style>x{}</style></head>"
                              "<body><div id=root></div><script>var a=1</script></body></html>") == 0
    assert visible_text_chars("<body><p>hello   world</p></body>") == len("hello world")


def test_is_js_shell():
    assert is_js_shell(10, 900, ["nuxt"]) is True          # empty server HTML, framework builds it
    assert is_js_shell(10, 900, []) is True                # text appears only after JS
    assert is_js_shell(4, 10, ["jquery"]) is False         # image page using jQuery is not a shell
    assert is_js_shell(1500, 1600, ["react"]) is False     # server-rendered
    assert is_js_shell(None, 900, ["react"]) is None       # server HTML unknown


# ---------- end to end against a local fixture site ----------

@pytest.fixture(scope="module")
def server(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    for f in SITE.rglob("*"):
        if f.is_file():
            dest = root / f.relative_to(SITE)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(f.read_bytes())
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *a, **k: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    index = root / "index.html"
    index.write_text(index.read_text(encoding="utf-8").replace("__PORT__", str(port)), encoding="utf-8")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def test_fetch_one_ok(server, browser, tmp_path):
    limiter = RateLimiter()
    robots = Robots(http_session(), limiter)
    meta = fetch_one(browser, robots, limiter, {"domain": "fixture", "site_url": server + "/"}, tmp_path)
    assert meta["status"] == "ok", meta
    assert meta["http_status"] == 200 and meta["title"] == "Fixture Brutal"
    assert (tmp_path / "rendered.html").read_text(encoding="utf-8").count("FIXTURE") == 1
    css = (tmp_path / "styles.css").read_text(encoding="utf-8")
    assert "margin: 0px" in css                       # @import-ed sheet, via CSSOM
    assert server + "/img/bg.png" in css              # relative url() made absolute
    assert ".cross-origin-rule" in css                # cross-origin sheet, via captured response
    assert ".injected" in css                         # rule added with insertRule()
    assert "border: 3px solid" in css                 # inline <style>
    assert css.index("margin: 0px") < css.index("font-family: monospace")  # import before importer
    assert meta["stylesheets_unavailable"] == 0
    for shot in ("desktop_1440.jpg", "mobile_390.jpg"):
        assert (tmp_path / shot).stat().st_size > 1000
    assert meta["page_weight_bytes"] > 0 and meta["js_shell"] is False
    assert any("monospace" in fam for fam, _ in meta["font_families"])
    json.dumps(meta)  # serialisable


def test_fetch_one_respects_robots(server, browser, tmp_path):
    limiter = RateLimiter()
    robots = Robots(http_session(), limiter)
    meta = fetch_one(browser, robots, limiter, {"domain": "fixture", "site_url": server + "/private/"}, tmp_path)
    assert meta["status"] == "blocked" and "robots" in meta["detail"]
    assert not (tmp_path / "rendered.html").exists()
