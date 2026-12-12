"""Align a dataset target (DESIGN.md) to the values measured on the live page (spec §5 Phase 14).

The 511 targets are third-party write-ups in two shapes (shadcn: flat tokens with fontFamily /
fontSize; webdesignhot: {display: {family, weights}, scale}), often written before the site's
last redesign. The fine-tuned model must learn to *copy* the Measured JSON in its prompt, so every
target gets one canonical front matter built from the measurement:

    colors      measured roles first (canvas, surface, ink, heading, muted, cta, cta-text, link,
                accent, border), then the target's own tokens whose colour was measured on the page
                (palette or CSS variables, within MATCH_DE), snapped to the measured hex. Target
                colours that were not seen on the page are dropped.
    typography  one entry per measured font role: the family really rendered, px size, weight,
                line height, letter spacing (pixels: category + similarTo, never a family).
    rounded     the measured radius scale; spacing: the measured spacing scale.

The prose (description and sections) keeps the target's taste but its values are snapped too:
a hex that matches a measured colour becomes that exact hex, and the target's font family for a
role becomes the family measured for it. Hexes in prose with no measured counterpart are counted
(`unmatched_body_hex`), not invented away; rows that disagree too much are filtered by the builder.

`value_fidelity()` scores any DESIGN.md (a target or a model's output) against its Measured JSON:
Phase 15's main metric, and the builder's check that every aligned target scores 1.0.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import yaml

WORKER = Path(__file__).resolve().parents[1] / "apps" / "worker"
if str(WORKER) not in sys.path:
    sys.path.insert(0, str(WORKER))
from worker.measure import Measured, _fmt, parse  # noqa: E402
from worker.palette import srgb_to_lab  # noqa: E402

MATCH_DE = 6.0  # CIE76: under this a target colour is taken to be the measured one (rounding, small retints)
EXACT_DE = 1.0
FRONT_MATTER = re.compile(r"^---\s*\n(.*?)\n---[ \t]*\n?(.*)$", re.S)
HEX_IN_TEXT = re.compile(r"#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})(?![0-9a-zA-Z])")
HEX_VALUE = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3}|[0-9a-fA-F]{8})$")
TOKEN_KEY = re.compile(r"[^a-z0-9-]+")
ROLE_KEYS = {"cta_text": "cta-text"}  # Measured role → front matter key
# Target typography token names → measured font role.
FONT_ROLE_PATTERNS = (
    ("mono", re.compile(r"mono|code")),
    ("display", re.compile(r"display|hero|h1\b|headline|jumbo|giant|mega")),
    ("label", re.compile(r"label|button|btn|caption|eyebrow|overline|nav|small|micro|tag|badge|cta|kicker")),
    ("heading", re.compile(r"heading|h2|h3|h4|title|subhead|section")),
    ("body", re.compile(r"body|paragraph|text|lead|copy|base|ui")),
)
GENERIC_FAMILIES = {
    "serif", "sans-serif", "monospace", "cursive", "fantasy", "system-ui", "ui-serif", "ui-sans-serif",
    "ui-monospace", "ui-rounded", "-apple-system", "blinkmacsystemfont", "inherit", "initial", "emoji", "math",
}
INSTRUCTION = (
    "Look at this website screenshot and write its DESIGN.md: YAML front matter with name, website, "
    "design_language, description, colors, typography, rounded and spacing tokens, followed by the sections "
    "Overview, Colors, Typography, Layout, Shapes & Depth, Components and Do's and Don'ts. Put the measured "
    "values below into the front matter exactly as given (colour roles, fonts, rounded and spacing scales); "
    "describe mood, style, layout, hierarchy and design language from the screenshot."
)


# ---------- parsing a DESIGN.md ----------

def split(md: str) -> tuple[dict, str] | None:
    """(front matter, body) or None when there is no parsable YAML front matter."""
    m = FRONT_MATTER.match(md.lstrip("﻿"))
    if not m:
        return None
    try:
        fm = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return None
    return (fm, m.group(2)) if isinstance(fm, dict) else None


def norm_hex(value: str) -> str | None:
    v = value.strip().lower()
    if not HEX_VALUE.match(v):
        return None
    if len(v) == 4:
        v = "#" + "".join(c * 2 for c in v[1:])
    return v[:7]  # alpha dropped: compared as the colour itself


def target_colors(fm: dict) -> list[tuple[str, str]]:
    """(token name, #rrggbb) for every colour in the target's front matter, nested ones flattened."""
    out: list[tuple[str, str]] = []

    def walk(prefix: str, v: Any) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                walk(f"{prefix}-{k}" if prefix else str(k), x)
        elif isinstance(v, str) and (h := norm_hex(v)):
            out.append((prefix, h))

    walk("", fm.get("colors"))
    return out


def primary_family(stack: Any) -> str | None:
    """First real family of a CSS font stack: "'Charlie Display', -apple-system, sans-serif" → Charlie Display."""
    if not isinstance(stack, str):
        return None
    for part in stack.split(","):
        name = part.strip().strip("'\"").strip()
        if name and name.lower() not in GENERIC_FAMILIES and not name.startswith("var("):
            return name
    return None


def first_family(stack: Any) -> str | None:
    """First entry of a font stack, generic keywords included."""
    if not isinstance(stack, str):
        return None
    name = stack.split(",")[0].strip().strip("'\"").strip()
    return name or None


def font_role(token: str) -> str | None:
    t = token.lower()
    for role, pattern in FONT_ROLE_PATTERNS:
        if pattern.search(t):
            return role
    return None


def target_families(fm: dict) -> dict[str, str]:
    """Measured font role → the family the target names for it (most used across its tokens)."""
    ty = fm.get("typography")
    if not isinstance(ty, dict):
        return {}
    votes: dict[str, Counter] = {}
    for token, v in ty.items():
        if not isinstance(v, dict):
            continue
        family = primary_family(v.get("fontFamily") or v.get("family"))
        role = font_role(str(token))
        if family and role:
            votes.setdefault(role, Counter())[family] += 1
    return {role: c.most_common(1)[0][0] for role, c in votes.items()}


# ---------- colour matching ----------

def _lab(hexes: list[str]) -> np.ndarray:
    rgb = np.array([[int(h[i:i + 2], 16) for i in (1, 3, 5)] for h in hexes], dtype=np.float64)
    return srgb_to_lab(rgb)


def measured_colors(m: Measured) -> list[str]:
    """Every colour measured on the page: roles, palette, CSS variables (alpha ones as their colour)."""
    seen: dict[str, None] = {}
    for h in [*m.colors.values(), *(s.hex for s in m.palette), *m.css_variables.values()]:
        if (n := norm_hex(h)) and (len(h) == 7 or h.lower().endswith("ff")):
            seen[n] = None
    return list(seen)


class Snapper:
    """Nearest measured colour for a target colour, if it is within MATCH_DE."""

    def __init__(self, measured: list[str]):
        self.hexes = measured
        self.lab = _lab(measured) if measured else np.zeros((0, 3))

    def snap(self, hex_: str) -> tuple[str | None, float]:
        if not self.hexes:
            return None, float("inf")
        d = np.linalg.norm(self.lab - _lab([hex_])[0], axis=1)
        i = int(np.argmin(d))
        return (self.hexes[i], float(d[i])) if d[i] <= MATCH_DE else (None, float(d[i]))


# ---------- alignment ----------

@dataclass
class Aligned:
    design_md: str
    stats: dict = field(default_factory=dict)


def align(design_md: str, measured: Measured | dict, *, name: str | None = None, website: str | None = None,
          design_language: str | None = None) -> Aligned | None:
    """The target rewritten to the measured values, or None when its front matter can't be read."""
    m = parse(measured)
    parts = split(design_md)
    if m is None or parts is None:
        return None
    fm, body = parts
    snapper = Snapper(measured_colors(m))

    # Colours: measured roles, then target tokens seen on the page.
    colors: dict[str, str] = {ROLE_KEYS.get(r, r): h for r, h in m.colors.items()}
    used = set(colors.values())
    tc = target_colors(fm)
    exact = near = 0
    for token, h in tc:
        snapped, de = snapper.snap(h)
        if snapped is None:
            continue
        exact += de <= EXACT_DE
        near += de > EXACT_DE
        key = TOKEN_KEY.sub("-", token.lower()).strip("-")[:40] or "color"
        if snapped in used or key in colors:
            continue
        colors[key] = snapped
        used.add(snapped)
    distinct_target = len({h for _, h in tc})
    matched_distinct = len({h for _, h in tc if snapper.snap(h)[0]})
    # Does the target know the page's main colours? Low = written for an older design (or wrong page).
    known = Snapper(sorted({h for _, h in tc}))
    core = [h for r, h in m.colors.items() if r in ("canvas", "ink", "cta")]
    role_agreement = sum(known.snap(h)[0] is not None for h in core) / len(core) if core else 0.0

    # Fonts: the target's family for a role → the family measured for it (DOM only).
    renames: dict[str, str] = {}
    if m.source == "dom":
        votes: dict[str, Counter] = {}
        for role, old in target_families(fm).items():
            new = m.fonts.get(role).family if role in m.fonts else None
            if new and new.lower() not in GENERIC_FAMILIES and old.lower() != new.lower():
                votes.setdefault(old, Counter())[new] += 1
        renames = {old: c.most_common(1)[0][0] for old, c in votes.items()}
        # A target family that is also measured for another role stays (e.g. one family, two roles).
        measured_names = {f.family.lower() for f in m.fonts.values() if f.family}
        renames = {o: n for o, n in renames.items() if o.lower() not in measured_names}
    else:
        for role, old in target_families(fm).items():
            f = m.fonts.get(role)
            if f and f.similar_to:
                renames.setdefault(old, f"a {f.category or 'typeface'} similar to {f.similar_to[0]}")

    def fix_text(text: str, counts: Counter) -> str:
        def sub(match: re.Match) -> str:
            h = norm_hex(match.group(0))
            snapped, _ = snapper.snap(h) if h else (None, 0)
            if snapped is None:
                counts["unmatched"] += 1
                return match.group(0)
            counts["snapped"] += 1
            counts["changed"] += snapped != match.group(0).lower()
            return snapped

        text = HEX_IN_TEXT.sub(sub, text)
        for old, new in sorted(renames.items(), key=lambda kv: -len(kv[0])):
            text, n = re.subn(rf"(?<![\w-]){re.escape(old)}(?![\w-])", new, text)
            counts["family_renamed"] += n
        return text

    counts: Counter = Counter()
    description = fix_text(str(fm.get("description") or "").strip(), counts)
    body = fix_text(body, counts)

    front = render_front_matter(
        name=name or str(fm.get("name") or ""),
        website=website or str(fm.get("website") or ""),
        design_language=design_language or str(fm.get("design_language") or "unlabeled"),
        description=description,
        colors=colors,
        m=m,
    )
    stats = {
        "target_colors": distinct_target,
        "matched_colors": matched_distinct,
        "color_agreement": round(matched_distinct / distinct_target, 3) if distinct_target else 0.0,
        "role_agreement": round(role_agreement, 3),
        "exact_tokens": exact,
        "near_tokens": near,
        "dropped_tokens": len(tc) - exact - near,
        "body_hex_snapped": counts["snapped"],
        "body_hex_changed": counts["changed"],
        "unmatched_body_hex": counts["unmatched"],
        "family_renames": renames,
        "family_mentions_renamed": counts["family_renamed"],
    }
    return Aligned(design_md=front + "\n" + body.lstrip("\n") if body.strip() else front, stats=stats)


# ---------- the canonical front matter ----------

def _q(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)  # a JSON string is a valid YAML double-quoted scalar


def _px(v: float) -> str:
    return f"{_fmt(v)}px"


def render_front_matter(*, name: str, website: str, design_language: str, description: str,
                        colors: dict[str, str], m: Measured) -> str:
    lines = ["---", f"name: {_q(name)}", f"website: {_q(website)}", f"design_language: {_q(design_language)}",
             f"description: {_q(' '.join(description.split()))}"]
    if colors:
        lines.append("colors:")
        lines += [f"  {k}: {_q(h)}" for k, h in colors.items()]
    if m.fonts:
        lines.append("typography:")
        for role, f in m.fonts.items():
            lines.append(f"  {role}:")
            if f.family:
                lines.append(f"    fontFamily: {_q(f.family)}")
            else:
                if f.category:
                    lines.append(f"    category: {_q(f.category)}")
                if f.similar_to:
                    lines.append(f"    similarTo: [{', '.join(_q(s) for s in f.similar_to)}]")
            if f.size is not None:
                lines.append(f"    fontSize: {_px(f.size)}")
            if f.weight is not None:
                lines.append(f"    fontWeight: {f.weight}")
            if f.line_height is not None:
                lines.append(f"    lineHeight: {_px(f.line_height)}")
            if f.letter_spacing is not None:
                lines.append(f"    letterSpacing: {_px(f.letter_spacing)}")
    if m.rounded:
        lines.append("rounded:")
        lines += [f"  {k}: {_px(v)}" for k, v in m.rounded.items()]
    if m.spacing:
        lines.append("spacing:")
        lines += [f"  {k}: {_px(v)}" for k, v in m.spacing.items()]
    lines.append("---")
    return "\n".join(lines) + "\n"


# ---------- value fidelity (Phase 15's metric; the builder's self-check) ----------

def _num(v: Any) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str) and (mt := re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*(px)?\s*", v)):
        return float(mt.group(1))
    return None


def value_fidelity(design_md: str, measured: Measured | dict) -> dict:
    """How exactly a DESIGN.md's front matter carries the measured values.

    colors  share of measured colour roles whose hex appears in `colors` (under its role name, or
            any name); `extra_colors` counts front matter colours that were never measured.
    fonts   share of measured font fields (family, size, weight per role) found on one typography
            entry: the role's own key first, otherwise the entry that matches best.
    shape   share of measured rounded and spacing values present in those scales.
    overall the mean over every checked value; front_matter_valid: YAML parsed with the 8 keys.
    """
    m = parse(measured)
    parts = split(design_md)
    out = {"front_matter_valid": False, "colors": 0.0, "fonts": 0.0, "shape": 0.0, "overall": 0.0, "extra_colors": 0}
    if m is None or parts is None:
        return out
    fm, _ = parts
    out["front_matter_valid"] = all(k in fm for k in ("name", "website", "design_language", "description")) \
        and all(k in fm for k, measured_group in (("colors", m.colors), ("typography", m.fonts), ("rounded", m.rounded),
                                                  ("spacing", m.spacing)) if measured_group)

    fm_hex = {h for _, h in target_colors(fm)}
    color_hits = [h in fm_hex for h in m.colors.values()]
    allowed = set(measured_colors(m))
    out["extra_colors"] = len(fm_hex - allowed)

    ty = fm.get("typography") if isinstance(fm.get("typography"), dict) else {}
    entries = {str(k): v for k, v in ty.items() if isinstance(v, dict)}

    def fields(f, e: dict) -> list[bool]:
        checks = []
        if f.family:
            fam = e.get("fontFamily") or e.get("family")
            # The first entry of the stack (a generic like system-ui counts: it is what was measured),
            # or its first real family.
            names = {n.lower() for n in (first_family(fam), primary_family(fam)) if n}
            checks.append(f.family.lower() in names)
        if f.size is not None:
            checks.append(_num(e.get("fontSize") or e.get("size")) == f.size)
        if f.weight is not None:
            checks.append(_num(e.get("fontWeight") or e.get("weight")) == f.weight)
        return checks

    font_hits: list[bool] = []
    for role, f in m.fonts.items():
        candidates = [entries[role]] if role in entries else list(entries.values())
        best = max((fields(f, e) for e in candidates), key=sum, default=fields(f, {}))
        font_hits += best

    shape_hits: list[bool] = []
    for group in ("rounded", "spacing"):
        want = getattr(m, group)
        have = fm.get(group)
        values = {_num(v) for v in (have.values() if isinstance(have, dict) else [])}
        shape_hits += [v in values for v in want.values()]

    def share(hits: list[bool]) -> float:
        return round(sum(hits) / len(hits), 4) if hits else 1.0

    out.update(colors=share(color_hits), fonts=share(font_hits), shape=share(shape_hits),
               overall=share(color_hits + font_hits + shape_hits))
    return out


def prompt_for(m: Measured | dict) -> str:
    """The training input text: the instruction plus the same Measured block the worker sends."""
    from worker.measure import prompt_block

    block = prompt_block(m)
    return f"{INSTRUCTION}\n\n{block}" if block else INSTRUCTION
