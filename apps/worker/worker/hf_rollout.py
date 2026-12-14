"""Switching to the fine-tuned HF model (COLOR_FONT_TOOLS.md Part 3): smoke test and rollout comparison.

    python -m worker hf-check                       # §19: endpoint up, valid DESIGN.md + valid SpecSections JSON
    python -m worker compare-models [--images 20] [--clusters 20] [--out folder] [--fresh]
                                                    # §18.9: the same local images / clusters through the
                                                    # fine-tuned model and the current provider, side by side

Both use the app's own settings (settings.json + keychain, like the desktop app). No prompt, reply or
key is logged; `compare-models` writes its documents into the output folder only.
"""

from __future__ import annotations

import html
import json
import re
import time
from contextlib import nullcontext
from pathlib import Path

from PIL import Image, ImageDraw

from . import cache, design, llm, metrics, model_prompt, spec
from .config import Settings
from .llm import Route

SECTIONS = ("Overview", "Colors", "Typography", "Layout", "Shapes & Depth", "Components", "Do's and Don'ts")
FM_KEYS = ("name", "website", "design_language", "description", "colors", "typography", "rounded", "spacing")
SMOKE_DOM = {"version": 1, "source": "dom", "scope": "page",
             "colors": {"canvas": "#0b0b0f", "surface": "#15151c", "ink": "#f4f4f5", "cta": "#ff4d2e"},
             "fonts": {"display": {"family": "Inter", "size": 64, "weight": 700, "lineHeight": 70.4, "letterSpacing": -1.28},
                       "body": {"family": "Inter", "size": 16, "weight": 400, "lineHeight": 24, "letterSpacing": 0}},
             "radii": {"button": 8, "card": 12}, "spacing": {"xs": 4, "sm": 8, "md": 16, "lg": 24, "xl": 32}}


def doc_checks(markdown: str) -> dict:
    """What the Part 3 metrics look at, from the text alone: front matter with the 8 keys, the 7
    sections, a design_language from the list, and repeated lines."""
    fm_ok, language = False, None
    match = re.match(r"^---\n(.*?)\n---\n", markdown, re.S)
    if match:
        keys = {m.group(1) for m in re.finditer(r"^([a-z_]+):", match.group(1), re.M)}
        fm_ok = all(k in keys for k in FM_KEYS)
        lang = re.search(r"^design_language:\s*\"?([a-z-]+)", match.group(1), re.M)
        language = lang.group(1) if lang else None
    heads = {re.sub(r"[^a-z]", "", h.lower()) for h in re.findall(r"^##\s+(.+?)\s*$", markdown, re.M)}
    lines = [ln.strip() for ln in markdown.splitlines() if len(ln.strip()) >= 20]
    return {"front_matter_valid": fm_ok,
            "sections_complete": all(re.sub(r"[^a-z]", "", s.lower()) in heads for s in SECTIONS),
            "design_language_ok": language in model_prompt.LANGUAGES,
            "repeat_lines": round(1 - len(set(lines)) / len(lines), 3) if lines else 0.0}


def _sample_page() -> Image.Image:
    """A small dark landing page: hero text, a button, three cards."""
    img = Image.new("RGB", (1280, 800), "#0b0b0f")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 1280, 64), fill="#15151c")
    d.text((80, 220), "Make it yours", fill="#f4f4f5")
    d.rounded_rectangle((80, 320, 260, 368), radius=8, fill="#ff4d2e")
    for i in range(3):
        d.rounded_rectangle((80 + i * 380, 480, 420 + i * 380, 720), radius=12, fill="#15151c")
    return img


def check(settings: Settings, out=print) -> bool:
    """§19 smoke test. True when every check passed."""
    from . import measure

    ok = True
    out(f"LLM_PROVIDER={settings.llm_provider} HF_MODEL={settings.hf_model} endpoint={'set' if settings.hf_ready else 'NOT SET'}")
    out("tasks: " + ", ".join(f"{t}→{settings.provider_for(t) or 'none'}" for t in ("analysis", "naming", "spec", "design")))
    if not settings.hf_ready:
        out("FAIL: HF_BASE_URL (https), HF_API_KEY and HF_MODEL must all be set")
        return False
    started = time.monotonic()
    up = llm.warm_up(settings)
    out(f"{'ok  ' if up else 'FAIL'} warm-up: {'up' if up else 'not up'} after {time.monotonic() - started:.0f}s")
    if not up:
        return False
    metrics.reset()
    m = measure.from_dom(SMOKE_DOM)
    text = design.prompt(m, {"title": "Smoke test", "url": "https://example.com", "dom": SMOKE_DOM})
    with cache.fresh(f"hf-check-{time.time()}"):
        started = time.monotonic()
        try:
            md = llm.markdown(settings, "design", text, design.model_image(_sample_page()),
                              max_tokens=settings.hf_max_tokens, max_side=design.MAX_SIDE)
            c = doc_checks(md)
            good = c["front_matter_valid"] and c["sections_complete"]
            ok &= good
            out(f"{'ok  ' if good else 'FAIL'} design: {time.monotonic() - started:.0f}s, {c}")
            missing = [h for h in m.colors.values() if h not in md]
            out(f"{'ok  ' if not missing else 'warn'} design: measured colours copied"
                + (f" (missing {', '.join(missing)})" if missing else ""))
        except Exception as err:  # noqa: BLE001 - report, don't crash
            ok = False
            out(f"FAIL design: {type(err).__name__}: {str(err)[:200]}")
        started = time.monotonic()
        try:
            refs = "[ref:a1b2c3] dark landing page, Inter, #0b0b0f canvas, #ff4d2e CTA\n[ref:d4e5f6] dark pricing page, same palette"
            result = llm.structured(settings, "spec", spec.SYSTEM, f"Board: “Smoke test” — 2 references.\n\nReferences:\n{refs}\n\n"
                                    "Write every section of design.md.", spec.SpecSections,
                                    route=Route("hf", settings.hf_model or ""))
            empty = [k for k, v in result.model_dump().items() if not v.strip()]
            ok &= not empty
            out(f"{'ok  ' if not empty else 'FAIL'} spec JSON (SpecSections): valid, {time.monotonic() - started:.0f}s"
                + (f", empty: {empty}" if empty else ""))
        except Exception as err:  # noqa: BLE001
            ok = False
            out(f"FAIL spec JSON: {type(err).__name__}: {str(err)[:200]}")
    hf = metrics.snapshot()["llm"].get("hf", {})
    out(f"hf calls {hf.get('calls')}, truncated {hf.get('truncated')}, p50 {hf.get('latency_ms_p50')} ms, "
        f"{hf.get('tokens_per_sec_p50')} tok/s")
    return ok


def compare(settings: Settings, db, user_id: str, *, images: int = 20, clusters: int = 20, out_dir: Path,
            fresh: bool = False, log=print) -> dict:
    """§18.9 rollout: each image (one per board first) and each kept or suggested cluster, written by
    the fine-tuned model and by the current provider. Writes <out>/<n>-<side>.md, results.json and
    compare.html (two columns)."""
    from .jobs import design_input

    if not settings.hf_ready or not settings.provider:
        raise SystemExit("compare-models needs the HF endpoint and an online provider (the current one) configured")
    sides = {"hf": Route("hf", settings.hf_model or ""),
             settings.provider: llm.routes(settings, "analysis")[0]}
    out_dir.mkdir(parents=True, exist_ok=True)
    picked = _pick_images(db, user_id, images)
    rows: list[dict] = []
    salt = cache.fresh(f"compare-{time.time()}") if fresh else nullcontext()
    with salt:
        for n, ref_id in enumerate(picked, 1):
            loaded = design_input(settings, db, user_id, ref_id)
            if loaded is None:
                continue
            image, measured, context = loaded
            row = {"n": n, "kind": "design", "id": ref_id, "title": context.get("title") or context.get("host") or ref_id}
            for side, route in sides.items():
                row[side] = _run(out_dir, f"{n:02d}-{side}", lambda r=route: _design_with(settings, r, image, measured, context))
            rows.append(row)
            log(f"[design {n}/{len(picked)}] {row['title'][:60]}: " + " | ".join(f"{s} {row[s]['summary']}" for s in sides))
        for k, (board_id, cluster) in enumerate(_pick_clusters(db, user_id, clusters), len(rows) + 1):
            board = spec.load_board(db, user_id, board_id, [], cluster["id"])
            if not board.refs:
                continue
            row = {"n": k, "kind": "spec", "id": cluster["id"], "title": cluster.get("name") or cluster["id"]}
            for side, route in sides.items():
                row[side] = _run(out_dir, f"{k:02d}-{side}", lambda r=route, b=board: spec.assemble(
                    b, spec.generate_sections(settings, db, b, r)))
            rows.append(row)
            log(f"[spec] {row['title'][:60]}: " + " | ".join(f"{s} {row[s]['summary']}" for s in sides))
    summary = {side: _summarize([r[side] for r in rows]) for side in sides}
    (out_dir / "results.json").write_text(json.dumps({"sides": {s: r.model for s, r in sides.items()}, "summary": summary,
                                                      "rows": rows}, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "compare.html").write_text(_html(rows, sides, summary, out_dir), encoding="utf-8")
    return summary


def _design_with(settings: Settings, route: Route, image, measured, context) -> str:
    text = design.prompt(measured, context)
    picture = design.model_image(image) if image is not None else None
    if route.provider == "hf":
        return design.clean(llm.markdown(settings, "design", text, picture, max_tokens=settings.hf_max_tokens,
                                         max_side=design.MAX_SIDE), measured)
    return design.clean(llm.structured(settings, "design", design.FALLBACK_SYSTEM, text, design.DesignDoc,
                                       [picture] if picture is not None else None, route=route).markdown, measured)


def _run(out_dir: Path, stem: str, call) -> dict:
    started = time.monotonic()
    try:
        md = call()
    except Exception as err:  # noqa: BLE001 - one failure is a result, not the end of the run
        return {"ok": False, "error": f"{type(err).__name__}: {str(err)[:200]}", "seconds": round(time.monotonic() - started, 1),
                "summary": "failed"}
    (out_dir / f"{stem}.md").write_text(md, encoding="utf-8")
    c = doc_checks(md)
    return {"ok": True, "file": f"{stem}.md", "seconds": round(time.monotonic() - started, 1), **c,
            "summary": f"{time.monotonic() - started:.0f}s fm={'y' if c['front_matter_valid'] else 'n'} "
                       f"sections={'y' if c['sections_complete'] else 'n'}"}


def _summarize(results: list[dict]) -> dict:
    done = [r for r in results if r["ok"]]
    pct = lambda key: round(100 * sum(bool(r.get(key)) for r in done) / len(done), 1) if done else None  # noqa: E731
    secs = sorted(r["seconds"] for r in done)
    return {"n": len(results), "failed": len(results) - len(done), "front_matter_valid_%": pct("front_matter_valid"),
            "sections_complete_%": pct("sections_complete"), "design_language_ok_%": pct("design_language_ok"),
            "seconds_p50": secs[len(secs) // 2] if secs else None}


def _pick_images(db, user_id: str, limit: int) -> list[str]:
    """Analysed images, one per board in turn, so every board is represented."""
    rows = db.select("references", {"user_id": f"eq.{user_id}", "select": "id,board_id", "order": "created_at.desc"})
    analysed = {a["reference_id"] for a in db.select("analyses", {"select": "reference_id"})}
    by_board: dict[str, list[str]] = {}
    for r in rows:
        if r["id"] in analysed:
            by_board.setdefault(r.get("board_id") or "", []).append(r["id"])
    out: list[str] = []
    while len(out) < limit and any(by_board.values()):
        for ids in by_board.values():
            if ids and len(out) < limit:
                out.append(ids.pop(0))
    return out


def _pick_clusters(db, user_id: str, limit: int) -> list[tuple[str, dict]]:
    if limit <= 0:
        return []
    rows = db.select("clusters", {"user_id": f"eq.{user_id}", "status": "neq.rejected", "select": "id,board_id,name,status"})
    rows.sort(key=lambda c: c.get("status") != "accepted")  # kept clusters first
    return [(c["board_id"], c) for c in rows[:limit]]


def _html(rows: list[dict], sides: dict, summary: dict, out_dir: Path) -> str:
    """One page: the summary per side, then each item's two documents next to each other."""
    names = list(sides)
    head = "".join(f"<th>{html.escape(s)} ({html.escape(sides[s].model)})</th>" for s in names)
    stats = "".join(f"<td><pre>{html.escape(json.dumps(summary[s], indent=1))}</pre></td>" for s in names)
    parts = ["<!doctype html><meta charset=utf-8><title>Model comparison</title><style>"
             "body{font:14px system-ui;margin:24px}table{border-collapse:collapse;width:100%;table-layout:fixed}"
             "td,th{border:1px solid #ddd;vertical-align:top;padding:8px}pre{white-space:pre-wrap;font:12px ui-monospace,monospace;"
             "max-height:70vh;overflow:auto;margin:0}h2{font-size:15px;margin:24px 0 6px}</style>",
             f"<h1>Fine-tuned vs current model</h1><table><tr>{head}</tr><tr>{stats}</tr></table>"]
    for row in rows:
        cells = []
        for s in names:
            res = row[s]
            if res.get("ok"):
                text = (out_dir / res["file"]).read_text(encoding="utf-8")
                cells.append(f"<td><b>{html.escape(res['summary'])}</b><pre>{html.escape(text)}</pre></td>")
            else:
                cells.append(f"<td><b>failed</b><pre>{html.escape(res.get('error', ''))}</pre></td>")
        parts.append(f"<h2>{row['n']}. {html.escape(row['kind'])}: {html.escape(str(row['title']))}</h2>"
                     f"<table><tr>{''.join(cells)}</tr></table>")
    return "".join(parts)
