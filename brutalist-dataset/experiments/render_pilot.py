"""Render a JustCreate baseline JSON bundle without executing it on the network."""
import argparse
from html import escape
import json
from pathlib import Path
import re
import sys

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.render_gate import check

parser = argparse.ArgumentParser()
parser.add_argument("source", type=Path)
parser.add_argument("out", type=Path)
args = parser.parse_args()
rows = json.loads(args.source.read_text(encoding="utf-8"))
args.out.mkdir(parents=True, exist_ok=True)
summary = []
sections = []

with sync_playwright() as playwright:
    browser = playwright.chromium.launch()
    for slug, row in rows.items():
        if not slug.isascii() or not slug.isalnum():
            raise ValueError(f"Invalid brief ID {slug!r}")
        dest = args.out / slug
        code = row["html"].strip()
        start = re.search(r"<(?:!doctype\s+html|html\b)", code, re.I)
        if start:
            code = code[start.start():]
        result = check(browser, slug, code, row["tokens"] or 0, dest)
        flags = [] if row["complete"] else ["incomplete HTML"]
        flags.extend(flag for flag in result["errors"] if flag != "token_cap")
        summary.append(dict(brief=slug, complete=row["complete"], flags=flags,
                            tokens=row["tokens"], seconds=row["seconds"]))
        notes = escape(", ".join(flags) or "Render checks passed")
        sections.append(f'<section><h2>{escape(row["brief"])}</h2><p>{notes}</p><div>'
                        + "".join(f'<a href="{slug}/{name}.png"><img loading="lazy" '
                                  f'src="{slug}/{name}.png" alt="{name} preview"></a>'
                                  for name in ("desktop_1440", "mobile_390"))
                        + "</div></section>")
    browser.close()

(args.out / "metrics.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
(args.out / "index.html").write_text(
    '<!doctype html><meta charset="utf-8"><title>JustCreate Qwen baseline</title>'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    '<style>body{font:16px system-ui;margin:24px}section{margin-bottom:32px}'
    'section div{display:grid;grid-template-columns:3fr 1fr;gap:12px}'
    'img{width:100%;max-height:650px;object-fit:contain;object-position:top}</style>'
    '<h1>JustCreate Qwen baseline</h1>' + "".join(sections), encoding="utf-8")
print(json.dumps(summary, indent=2))
