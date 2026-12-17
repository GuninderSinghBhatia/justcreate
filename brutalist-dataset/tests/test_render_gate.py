from playwright.sync_api import sync_playwright
from src.render_gate import check


def test_render_gate(tmp_path):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        def render(html, tokens=100):
            return check(browser, "fixture.invalid", "<!doctype html>" + html, tokens, tmp_path)
        bad = render('<img src="https://example.invalid/x"><div style="width:500px">wide</div>'
                     '<script>throw Error("bad")</script>', 6001)
        assert {"page_error", "console_error", "mobile_overflow", "token_cap"} <= set(bad["errors"])
        assert "blank_mobile_390" in render("<body></body>")["errors"]
        good = render('<body><script>document.body.innerHTML="<h1>OK</h1>"</script>')
        assert not good["errors"]
        assert good["status"] == "review"  # No original screenshots for the fixture.
        assert len(list(tmp_path.glob("*.png"))) == 2
        browser.close()
