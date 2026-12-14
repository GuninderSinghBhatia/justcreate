"""Scores for a generated DESIGN.md (spec §3.14 metrics, §5 Phase 15). Pure Python, no GPU.

Per output, against its dataset row (Measured JSON + labels):

    value fidelity       align.value_fidelity(): measured colour roles, font family/size/weight,
                         rounded and spacing values present in the front matter (target ~100%).
    role sensibility     share of measured colour roles written under their own role key with the
                         measured hex (canvas → canvas, ink → ink, cta → cta ...).
    front_matter_valid   YAML parses, the 4 identity keys plus every measured group are there.
    sections_complete    all 7 sections as `## ` headings.
    design_language_acc  front matter design_language equals the row's label (rows labelled
                         "unlabeled" are left out of this one).
    invented_hex         hexes anywhere in the output that were never measured on the page.
    invented_font        typography families that were never measured.
    cut_off              generation stopped at max_new_tokens (no end token).
    repeat_lines_%       share of non-trivial lines that repeat an earlier line.
    repeat_8grams_%      share of word 8-grams that repeat an earlier one.
    latency_s, output_tokens, tokens_per_s.

`summarize()` averages them over a run (percentages for the booleans and shares).
"""

from __future__ import annotations

import re
from statistics import mean, median
from typing import Any

import align
from worker import design
from worker.measure import parse
from worker.model_prompt import from_v3

SECTIONS = ("Overview", "Colors", "Typography", "Layout", "Shapes & Depth", "Components", "Do's and Don'ts")
HEADING = re.compile(r"^##\s+(.+?)\s*$", re.M)
WORD = re.compile(r"\w+")


def _section_key(s: str) -> str:
    return re.sub(r"[^a-z]+", "", s.lower().replace("’", "'"))


def sections_complete(md: str) -> bool:
    have = {_section_key(h) for h in HEADING.findall(md)}
    return all(_section_key(s) in have for s in SECTIONS)


def repeat_lines(md: str) -> float:
    lines = [ln.strip() for ln in md.splitlines() if len(ln.strip()) >= 20 and not ln.strip().startswith("|-")]
    if not lines:
        return 0.0
    seen: set[str] = set()
    dup = 0
    for ln in lines:
        dup += ln in seen
        seen.add(ln)
    return dup / len(lines)


def repeat_ngrams(md: str, n: int = 8) -> float:
    words = WORD.findall(md.lower())
    grams = [tuple(words[i:i + n]) for i in range(len(words) - n + 1)]
    if not grams:
        return 0.0
    seen: set[tuple] = set()
    dup = 0
    for g in grams:
        dup += g in seen
        seen.add(g)
    return dup / len(grams)


def role_sensibility(fm: dict, m) -> float:
    colors = fm.get("colors") if isinstance(fm.get("colors"), dict) else {}
    have = {str(k).lower(): align.norm_hex(v) for k, v in colors.items() if isinstance(v, str)}
    hits = [have.get(align.ROLE_KEYS.get(role, role)) == hex_ for role, hex_ in m.colors.items()]
    return sum(hits) / len(hits) if hits else 1.0


def invented_fonts(fm: dict, m) -> int:
    ty = fm.get("typography") if isinstance(fm.get("typography"), dict) else {}
    measured = {f.family.lower() for f in m.fonts.values() if f.family}
    measured |= {s.lower() for f in m.fonts.values() for s in (f.similar_to or [])}
    out = set()
    for v in ty.values():
        if not isinstance(v, dict):
            continue
        fam = align.first_family(v.get("fontFamily") or v.get("family"))
        if fam and fam.lower() not in measured and fam.lower() not in align.GENERIC_FAMILIES:
            out.add(fam.lower())
    return len(out)


repair = design.repair  # the worker applies the same fix to HF replies (design.clean)


def score(output: str, row: dict[str, Any], *, cut_off: bool = False, latency_s: float | None = None,
          output_tokens: int | None = None, repaired: bool = False) -> dict[str, Any]:
    """Every metric for one generated DESIGN.md. `row` is a dataset metadata row (measured, design_language).
    `repaired=True` scores `repair(output)` (format slips fixed) and records whether it changed anything."""
    fixed = repair(output) if repaired else output
    changed = fixed != output
    output = fixed
    # Phase 14 rows store our Measured; v3 rows (screenshot-to-design-md-v3) the dataset's own shape.
    m = parse(row["measured"]) or from_v3(row["measured"])
    vf = align.value_fidelity(output, m if m is not None else row["measured"])
    parts = align.split(output)
    fm = parts[0] if parts else {}
    allowed = set(align.measured_colors(m)) if m else set()
    out_hex = {h for raw in align.HEX_IN_TEXT.findall(output) if (h := align.norm_hex(raw))}
    label = row.get("design_language")
    got = str(fm.get("design_language") or "").strip().lower() if fm else ""
    s = {
        "front_matter_valid": vf["front_matter_valid"],
        "value_fidelity": vf["overall"],
        "colors_fidelity": vf["colors"],
        "fonts_fidelity": vf["fonts"],
        "shape_fidelity": vf["shape"],
        "role_sensibility": role_sensibility(fm, m) if (fm and m) else 0.0,
        "extra_colors": vf["extra_colors"],
        "invented_hex": len(out_hex - allowed),
        "invented_font": invented_fonts(fm, m) if (fm and m) else 0,
        "sections_complete": sections_complete(output),
        "design_language": got or None,
        "design_language_ok": None if (not label or label == "unlabeled") else got == label.lower(),
        "cut_off": cut_off,
        "repeat_lines": repeat_lines(output),
        "repeat_8grams": repeat_ngrams(output),
    }
    if repaired:
        s["repaired"] = changed
    if latency_s is not None:
        s["latency_s"] = latency_s
    if output_tokens is not None:
        s["output_tokens"] = output_tokens
        if latency_s:
            s["tokens_per_s"] = output_tokens / latency_s
    return s


PERCENT = ("front_matter_valid", "value_fidelity", "colors_fidelity", "fonts_fidelity", "shape_fidelity",
           "role_sensibility", "sections_complete", "cut_off", "repeat_lines", "repeat_8grams", "repaired")
AVERAGE = ("extra_colors", "invented_hex", "invented_font", "output_tokens", "latency_s", "tokens_per_s")


def summarize(scores: list[dict]) -> dict[str, Any]:
    """Run-level numbers: % for shares/booleans, means for counts, p50/p95 latency."""
    out: dict[str, Any] = {"n": len(scores)}
    if not scores:
        return out
    for k in PERCENT:
        vals = [float(s[k]) for s in scores if s.get(k) is not None]
        if vals:
            out[f"{k}_%"] = round(100 * mean(vals), 2)
    dl = [s["design_language_ok"] for s in scores if s.get("design_language_ok") is not None]
    if dl:
        out["design_language_acc_%"] = round(100 * mean(dl), 2)
        out["design_language_n"] = len(dl)
    out["value_fidelity_exact_%"] = round(100 * mean(s["value_fidelity"] == 1.0 for s in scores), 2)
    for k in AVERAGE:
        vals = [float(s[k]) for s in scores if s.get(k) is not None]
        if vals:
            out[f"{k}_avg"] = round(mean(vals), 2)
    lat = sorted(float(s["latency_s"]) for s in scores if s.get("latency_s") is not None)
    if lat:
        out["latency_p50_s"] = round(median(lat), 2)
        out["latency_p95_s"] = round(lat[min(len(lat) - 1, int(round(0.95 * (len(lat) - 1))))], 2)
    return out
