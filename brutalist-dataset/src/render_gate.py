"""Offline Tier B render pilot. Save both screenshots and flag visual mismatches for review."""
import argparse
import hashlib
import json
import os
from pathlib import Path

from PIL import Image, ImageChops, ImageStat
from playwright.sync_api import sync_playwright
from tokenizers import Tokenizer

from src.common import DATA, select_rows
from src.fetch_site import DESKTOP, MOBILE, MAX_SHOT_HEIGHT
from src.sol_batch import EXCLUDED


def visual_check(shot, original):
    with Image.open(shot) as image:
        rgb = image.convert("RGB")
        blank = max(ImageStat.Stat(rgb).stddev) < 2
        grid = rgb.resize((16, 24), Image.Resampling.BOX)
    if not original.exists():
        return blank, None
    with Image.open(original) as image:
        reference = image.convert("RGB").resize(grid.size, Image.Resampling.BOX)
    distance = sum(ImageStat.Stat(ImageChops.difference(grid, reference)).mean) / 765
    return blank, round(distance, 4)


def check(browser, domain, html, tokens, out):
    errors, review, distances = set(), [], {}
    if tokens > 6000:
        errors.add("token_cap")
    if domain in EXCLUDED:
        errors.add("host_error")
    out.mkdir(parents=True, exist_ok=True)
    for name, (width, height) in (("desktop_1440", DESKTOP), ("mobile_390", MOBILE)):
        ctx = browser.new_context(viewport={"width": width, "height": height},
                                  offline=True, service_workers="block", accept_downloads=False)
        try:
            url = "https://render.invalid/"
            served = False
            def block(route):
                nonlocal served
                if not served and route.request.url == url and route.request.is_navigation_request():
                    served = True
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html,
                                  headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                           "script-src 'unsafe-inline'; img-src data: blob:; font-src data:; "
                                           "media-src data: blob:; base-uri 'none'; form-action 'none'"})
                    return
                errors.add("external_request")
                route.abort()
            ctx.route("**/*", block)
            page = ctx.new_page()
            page.set_default_timeout(12000)
            page.on("pageerror", lambda _: errors.add("page_error"))
            page.on("requestfailed", lambda _: errors.add("failed_request"))
            page.on("console", lambda msg: errors.add("console_error") if msg.type == "error" else None)
            page.goto(url)
            page.wait_for_timeout(350)
            sw, sh = page.evaluate("[document.documentElement.scrollWidth,document.documentElement.scrollHeight]")
            if width == 390 and sw > width + 1:
                errors.add("mobile_overflow")
            shot = out / (name + ".png")
            page.screenshot(path=shot, animations="disabled", clip={
                "x": 0, "y": 0, "width": width, "height": min(max(sh, height), MAX_SHOT_HEIGHT)})
            blank, distance = visual_check(shot, DATA / "raw" / domain / (name + ".jpg"))
            distances[name] = distance
            if blank:
                errors.add("blank_" + name)
            if distance is None or distance > 0.35:
                review.append(name)
        finally:
            ctx.close()
    return dict(domain=domain, tokens=tokens, errors=sorted(errors), review=review, rgb_distance=distances,
                status="reject" if errors else "review" if review else "pass")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope", default="pilot")
    parser.add_argument("--tokenizer", type=Path)
    args = parser.parse_args()
    cache = Path(os.environ.get("HF_HUB_CACHE", "D:/hf-cache"))
    path = args.tokenizer or next(cache.glob("models--Qwen--Qwen3.5-4B/snapshots/*/tokenizer.json"))
    tokenizer = Tokenizer.from_file(str(path))
    suffix = args.scope if args.scope in ("all", "pilot") else "custom"
    report = DATA / f"render_{suffix}.jsonl"
    cache = DATA / "render_cache"
    cache.mkdir(exist_ok=True)
    version = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    temporary = report.with_suffix(".tmp")
    with sync_playwright() as p, temporary.open("w", encoding="utf8") as f:
        browser = p.chromium.launch()
        for row in select_rows(args.scope):
            domain = row["domain"]
            source = DATA / "tierB" / (domain + ".html")
            if not source.exists():
                continue
            try:
                html = source.read_text(encoding="utf8")
                out = DATA / "screenshots" / domain
                key = hashlib.sha256((version + str(path) + str(path.stat().st_mtime_ns) + html).encode()).hexdigest()
                saved = cache / (domain + ".json")
                prior = json.loads(saved.read_text(encoding="utf8")) if saved.exists() else {}
                if prior.get("key") == key and all((out / name).exists() for name in ("desktop_1440.png", "mobile_390.png")):
                    result = prior["result"]
                else:
                    n = len(tokenizer.encode(html, add_special_tokens=False).ids)
                    result = check(browser, domain, html, n, out)
                    temp = saved.with_suffix(".tmp")
                    temp.write_text(json.dumps(dict(key=key, result=result)), encoding="utf8")
                    temp.replace(saved)
            except Exception as exc:
                result = dict(domain=domain, status="error", errors=[str(exc)[:200]])
            print(json.dumps(result), file=f, flush=True)
            print(domain, result["status"], result["errors"], flush=True)
        browser.close()
    temporary.replace(report)


if __name__ == "__main__":
    main()
