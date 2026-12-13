"""Eval of the Color Tool and Font Tool against DOM ground truth (COLOR_FONT_TOOLS.md §7).

    cd apps/worker
    uv run python tools/eval_tools.py [--limit 200] [--workers 3] [--out ../../training/out/eval_tools.json]

Test set: the site renders from training/ (render_sites.mjs): shot.png is what Chromium drew,
dom.json is what the extension's DOM measure read from the same page (exact colours, the font
each role really renders). Only renders that loaded (render.json ok, not blocked) are used, sorted
by brand, the first --limit of them. The tools see the top TOP_PX px of the shot (two
viewports), the part with the hero and most of the type.

Metrics:
  palette exact   DOM palette colours covering ≥ 2% of the page that the tool's palette has within
                  ΔE 2 (CIE76): "exact pixel values"
  role accuracy   canvas, ink, cta: tool role within ΔE 5 of the DOM role (missing = wrong); ΔE 2
                  shown too
  font category   display / heading / body roles whose DOM family has a known category: the tool's
                  category for that role (falling back heading→display, label→body) matches
  font top-3      the same roles, where the DOM family is one the matcher knows (Google families in
                  font_refs, system fonts on this machine): it's in the top 3. Scored with no
                  confidence threshold, Stage A alone and Stage A+B, from the same OCR pass.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

# One BLAS / ONNX thread per worker process: several processes × all cores ran out of memory.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
RENDERS = ROOT.parents[1] / "training" / "out" / "render"
TOP_PX = 1600
ROLE_DE = 5.0
EXACT_DE = 2.0

# DOM family (lowercase) → the family the matcher calls it. Chromium on Windows resolves the
# generic and Apple system names to these.
ALIASES = {
    "inter variable": "Inter", "intervariable": "Inter", "inter display": "Inter", "inter tight": "Inter",
    "geistsans": "Geist", "geist sans": "Geist", "geistmono": "Geist Mono",
    "source sans pro": "Source Sans 3", "ibm plex sans var": "IBM Plex Sans",
    "system-ui": "Segoe UI", "-apple-system": "Segoe UI", "blinkmacsystemfont": "Segoe UI", "ui-sans-serif": "Segoe UI",
    "sans-serif": "Arial", "helvetica": "Arial", "helvetica neue": "Arial", "arial": "Arial",
    "ui-monospace": "Consolas", "monospace": "Consolas", "sfmono-regular": "Consolas", "menlo": "Consolas",
    "times": "Times New Roman", "serif": "Times New Roman", "ui-serif": "Times New Roman",
}
# Commercial faces we can't match by name but whose category is clear.
CATEGORIES = {
    "graphik": "grotesk", "aktiv-grotesk": "grotesk", "aktiv grotesk": "grotesk", "abc diatype": "grotesk",
    "gtamerica": "grotesk", "gt america": "grotesk", "calibre": "grotesk", "mona sans": "grotesk",
    "sf pro display": "grotesk", "sf pro text": "grotesk", "whitney ssm": "grotesk", "suisse intl": "grotesk",
    "neue haas grotesk": "grotesk", "neue montreal": "grotesk", "circularxx": "geometric sans",
    "circular": "geometric sans", "brown": "geometric sans", "avantt": "geometric sans", "futura": "geometric sans",
    "proxima nova": "geometric sans", "gilroy": "geometric sans", "satoshi": "geometric sans",
    "general sans": "geometric sans",
}


def known() -> tuple[dict[str, str], dict[str, str]]:
    """family → category for every family the matcher can return; lowercase name → family."""
    from worker import font_match, font_refs

    cats = {f[0]: f[1] for f in font_refs.FAMILIES}
    for fam, (cat, _) in font_match.system_fonts().items():
        cats[fam] = cat
    for fam in font_match.fontshare_families():
        cats[fam] = font_match.FONTSHARE[fam]
    return cats, {f.lower(): f for f in cats}


def truth(dom_font: dict) -> tuple[str | None, str | None, bool]:
    """(family as the matcher names it, category, whether the matcher can return that family)."""
    cats, lower = known()
    raw = (dom_font.get("family") or "").strip().lower()
    family = ALIASES.get(raw) or lower.get(raw)
    if family and family in cats:
        return family, cats[family], True
    return None, CATEGORIES.get(raw), False


def evaluate_site(brand: str) -> dict | None:
    try:
        return _evaluate_site(brand)
    except Exception as err:  # noqa: BLE001 - one bad page must not end a 200-site run
        print(f"  ! {brand}: {type(err).__name__}: {str(err)[:120]}", file=sys.stderr)
        return None


def _evaluate_site(brand: str) -> dict | None:
    from PIL import Image

    from worker import fonts, tools

    folder = RENDERS / brand
    try:
        dom = json.loads((folder / "dom.json").read_text(encoding="utf-8"))
        img = Image.open(folder / "shot.png").convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    img = img.crop((0, 0, img.width, min(img.height, TOP_PX)))
    t0 = time.time()
    lines = fonts.read_text(img)
    color = tools.color_tool(img, text_boxes=[line.box for line in lines])
    t_color = time.time() - t0

    out: dict = {"brand": brand, "colors": {}, "fonts": {}, "seconds": {}}
    # palette exactness
    dom_pal = [p["hex"] for p in dom.get("palette") or [] if p.get("share", 0) >= 0.02]
    tool_pal = [p["hex"] for p in color["palette"]]
    out["palette"] = [min((tools.delta_e(h, t) for t in tool_pal), default=99.0) <= EXACT_DE for h in dom_pal]
    for role in ("canvas", "ink", "cta"):
        want = (dom.get("colors") or {}).get(role)
        if not want:
            continue
        got = color["roles"].get(role)
        out["colors"][role] = round(tools.delta_e(want, got), 2) if got else None

    t1 = time.time()
    refs = fonts.references()
    measured = fonts.measure_lines(img, lines, refs)
    groups: dict[str, list] = {}
    for m in measured:
        groups.setdefault(m.role, []).append(m)
    fallback = {"display": ("display", "heading"), "heading": ("heading", "display", "body"), "body": ("body", "label")}
    for role in ("display", "heading", "body"):
        df = (dom.get("fonts") or {}).get(role)
        if not df:
            continue
        family, category, matchable = truth(df)
        if not category:
            continue
        items = next((groups[r] for r in fallback[role] if r in groups), None)
        row = {"truth": family or df.get("family"), "category": category, "matchable": matchable}
        if items:
            for stage, b in (("a", False), ("ab", True)):
                g = fonts.guess_with_crops(items, refs, stage_b=b)
                if g:
                    row[stage] = {"category": g.category, "top3": [s.family for s in g.similar_to[:3]]}
        out["fonts"][role] = row
    out["seconds"] = {"color": round(t_color, 1), "fonts": round(time.time() - t1, 1)}
    return out


def sites(limit: int) -> list[str]:
    out = []
    for folder in sorted(RENDERS.iterdir()):
        try:
            info = json.loads((folder / "render.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if info.get("ok") and not info.get("blocked") and (folder / "shot.png").exists() and (folder / "dom.json").exists():
            out.append(folder.name)
    return out[:limit]


def summarise(results: list[dict]) -> dict:
    pal = [x for r in results for x in r["palette"]]
    s: dict = {"sites": len(results), "palette_exact": _rate(pal), "palette_colours": len(pal), "roles": {}}
    for role in ("canvas", "ink", "cta"):
        des = [r["colors"][role] for r in results if role in r["colors"]]
        s["roles"][role] = {"n": len(des), "within_5": _rate([d is not None and d <= ROLE_DE for d in des]),
                            "within_2": _rate([d is not None and d <= EXACT_DE for d in des])}
    s["role_accuracy"] = _rate([d is not None and d <= ROLE_DE for r in results for d in r["colors"].values()])
    rows = [row for r in results for row in r["fonts"].values()]
    for stage in ("a", "ab"):
        cat = [row.get(stage, {}).get("category") == row["category"] for row in rows]
        top = [row["truth"] in row.get(stage, {}).get("top3", []) for row in rows if row["matchable"]]
        s[f"stage_{stage}"] = {"category": _rate(cat), "category_n": len(cat), "top3": _rate(top), "top3_n": len(top)}
    s["seconds_per_site"] = {k: round(sum(r["seconds"][k] for r in results) / max(1, len(results)), 1)
                             for k in ("color", "fonts")}
    return s


def _rate(xs: list[bool]) -> float | None:
    return round(sum(xs) / len(xs), 3) if xs else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--out", type=Path, default=ROOT.parents[1] / "training" / "out" / "eval_tools.json")
    ap.add_argument("--fresh", action="store_true", help="ignore sites already scored in <out>.jsonl")
    args = ap.parse_args()
    brands = sites(args.limit)
    # One JSON line per finished site: a run that dies (memory, a reboot) resumes where it stopped.
    partial = args.out.with_suffix(".jsonl")
    done: dict[str, dict] = {}
    if partial.exists() and not args.fresh:
        for line in partial.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            done[r["brand"]] = r
    todo = [b for b in brands if b not in done]
    print(f"{len(brands)} sites, {len(done)} already scored", file=sys.stderr)
    # --workers 1 runs in this process: no pool to stall, and memory stays flat (one OCR engine).
    pool = ProcessPoolExecutor(args.workers) if args.workers > 1 else None
    results_iter = pool.map(evaluate_site, todo) if pool else map(evaluate_site, todo)
    with partial.open("w" if args.fresh else "a", encoding="utf-8") as log:
        for i, r in enumerate(results_iter, 1):
            if r:
                done[r["brand"]] = r
                log.write(json.dumps(r) + "\n")
                log.flush()
            if i % 20 == 0:
                print(f"  {i}/{len(todo)}", file=sys.stderr)
    if pool:
        pool.shutdown()
    results = [done[b] for b in brands if b in done]
    summary = summarise(results)
    args.out.write_text(json.dumps({"summary": summary, "sites": results}, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
