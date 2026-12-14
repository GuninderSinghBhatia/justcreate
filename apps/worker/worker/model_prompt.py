"""The fine-tuned model's input, exactly as in its training data (COLOR_FONT_TOOLS.md §18.4).

The v3 model (`guninder07/justcreate-designmd-qwen3.5-4b-v3`) was trained on
`guninder07/screenshot-to-design-md-v3`, whose rows hold one user turn: the screenshot, then

    HEAD
    Write the DESIGN.md for <name> (<website>):
    RULES
    MEASURED VALUES (source: <source>):
    ```json
    <the v3 measured dict, json.dumps(indent=1)>
    ```

`prompt()` rebuilds that text character for character (tests/test_model_prompt.py checks it against
dataset rows). `to_v3()` turns our `Measured` into the v3 measured dict (its key names, order and
units: font sizes "16px", line height as a ratio, letter spacing in em, radii by element);
`from_v3()` goes back, so training/metrics.py can score outputs against v3 rows.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

from .measure import Measured, MeasuredFont, parse

HEAD = (
    "You are given a website screenshot (top of the page) and MEASURED VALUES that code extracted from the page.\n"
    "The measured values are exact: copy every colour hex, font family, size, weight, line height, letter spacing, radius and\n"
    "spacing value into the front matter exactly as given, and do not invent colours or fonts that are not listed. Describe\n"
    "only what is visible in the screenshot.\n\n"
)
LANGUAGES = ("editorial", "dark-tech", "playful-illustrative", "minimalism", "corporate", "cyberpunk-terminal",
             "luxury-cinematic", "glassmorphism", "claymorphism", "retro", "brutalism")
RULES = (
    "- YAML front matter with exactly these keys: name, website, design_language, description, colors, typography, rounded, spacing.\n"
    f"- design_language must be one of: {', '.join(LANGUAGES)}.\n"
    "- Then exactly these sections in this order: ## Overview, ## Colors, ## Typography, ## Layout, ## Shapes & Depth,\n"
    "  ## Components, ## Do's and Don'ts (as a **Do** bullet list and a **Don't** bullet list).\n\n"
)
# Our colour roles → the dataset's (heading and cta_text have no v3 role).
COLOR_ROLES = {"canvas": "canvas", "surface": "surface", "ink": "ink", "muted": "ink-muted", "cta": "cta",
               "link": "link", "accent": "accent", "border": "border"}
COLOR_ORDER = ("canvas", "surface", "ink", "ink-muted", "cta", "link", "accent", "border")
TYPE_ORDER = ("display", "heading", "subheading", "body", "nav", "button", "label", "mono")
RADIUS_ORDER = ("button", "input", "card", "image")
NORMAL_LINE_HEIGHT = 1.2  # CSS `line-height: normal` in browsers, for a ratio the dataset always has
TITLE_SPLIT = re.compile(r"\s+[|\-–—·:•]\s+")


def prompt(v3: dict | None, name: str, website: str) -> str:
    """The training prompt for one page. `v3`: the measured dict in the dataset's shape (to_v3)."""
    v3 = v3 or {"source": "pixels", "colors": {}, "typography": {}, "rounded": {}, "spacing": {}, "shadows": [], "contrast": {}}
    block = json.dumps(v3, indent=1, ensure_ascii=False)
    return (f"{HEAD}Write the DESIGN.md for {_line(name)} ({_line(website)}):\n{RULES}"
            f"MEASURED VALUES (source: {v3.get('source', 'dom')}):\n```json\n{block}\n```")


def to_v3(measured: Measured | dict | None, dom: Any = None) -> dict | None:
    """Our Measured → the v3 measured dict. `dom`: the extension's raw DomMeasured when there is one;
    its `elements` add the nav and button text styles the dataset has."""
    m = parse(measured.model_dump() if isinstance(measured, Measured) else measured)
    if m is None:
        return None
    colors = {COLOR_ROLES[r]: h for r, h in m.colors.items() if r in COLOR_ROLES}
    colors = {r: colors[r] for r in COLOR_ORDER if r in colors}
    fonts: dict[str, MeasuredFont] = dict(m.fonts)
    if m.source == "dom":
        for role, f in _dom_elements(dom).items():
            fonts.setdefault(role, f)
    typography = {r: _font(fonts[r]) for r in TYPE_ORDER if r in fonts}
    typography |= {r: _font(f) for r, f in fonts.items() if r not in typography}
    if m.radii:
        rounded = {k: _px(m.radii[k]) for k in RADIUS_ORDER if k in m.radii}
    else:
        rounded = {k: _px(v) for k, v in m.rounded.items()}
    contrast = {}
    for role in ("ink", "cta"):
        if role in m.colors and "canvas" in m.colors:
            contrast[f"{role}/canvas"] = round(_contrast(m.colors[role], m.colors["canvas"]), 2)
    return {"source": m.source, "colors": colors, "typography": typography, "rounded": rounded,
            "spacing": {k: _px(v) for k, v in m.spacing.items()}, "shadows": [], "contrast": contrast}


def from_v3(v3: dict | str | None) -> Measured | None:
    """A dataset row's measured dict → Measured (for scoring). css-source rows count as DOM values."""
    if isinstance(v3, str):
        try:
            v3 = json.loads(v3)
        except ValueError:
            return None
    if not isinstance(v3, dict) or "typography" not in v3:
        return None
    back = {v: k for k, v in COLOR_ROLES.items()}
    colors = {back.get(r, r): h.lower() for r, h in (v3.get("colors") or {}).items() if isinstance(h, str)}
    fonts = {}
    for role, t in (v3.get("typography") or {}).items():
        if not isinstance(t, dict):
            continue
        size = _number(t.get("fontSize"))
        family = t.get("fontFamily") if isinstance(t.get("fontFamily"), str) else None
        similar = []
        if family and family.lower().startswith("similar to "):
            similar, family = [family[len("similar to "):]], None
        ratio = t.get("lineHeight")
        line = ratio * size if isinstance(ratio, (int, float)) and size else _number(ratio)
        spacing = t.get("letterSpacing")
        letter = None
        if isinstance(spacing, str) and spacing.endswith("em") and size:
            letter = (_number(spacing[:-2]) or 0.0) * size
        elif spacing is not None:
            letter = _number(spacing)
        weight = t.get("fontWeight")
        fonts[role] = MeasuredFont(family=family, similar_to=similar, size=size,
                                   weight=int(weight) if isinstance(weight, (int, float)) else None,
                                   line_height=round(line, 2) if line else None,
                                   letter_spacing=round(letter, 3) if letter is not None else None)
    scale = lambda d: {k: n for k, v in (d or {}).items() if (n := _number(v)) is not None}  # noqa: E731
    return Measured(source="pixels" if v3.get("source") == "pixels" else "dom", scope="page",
                    units="image px" if v3.get("source") == "pixels" else "css px", colors=colors,
                    contrast={k: float(v) for k, v in (v3.get("contrast") or {}).items() if isinstance(v, (int, float))},
                    fonts=fonts, rounded=scale(v3.get("rounded")), spacing=scale(v3.get("spacing")))


def site(context: dict | None) -> tuple[str, str]:
    """(name, website) for the prompt's "Write the DESIGN.md for <name> (<website>)" line: the
    site's name from the page title (the part that matches the host, else the shortest part), and
    the page's origin. Images with no page get a neutral name."""
    context = context or {}
    url = context.get("url") or ""
    host = (context.get("host") or urlsplit(url).hostname or "").lower()
    parts = urlsplit(url)
    website = f"{parts.scheme}://{parts.hostname}" if parts.scheme in ("http", "https") and parts.hostname else \
        (f"https://{host}" if host else "unknown")
    label = re.sub(r"[^a-z0-9]", "", (host.removeprefix("www.").split(".") or [""])[0])
    pieces = [p.strip() for p in TITLE_SPLIT.split(" ".join(str(context.get("title") or "").split())) if p.strip()]
    for piece in pieces:
        if label and re.sub(r"[^a-z0-9]", "", piece.lower()) == label:
            return _line(piece), website
    if pieces:
        short = min(pieces, key=len)
        if len(short) <= 40:
            return _line(short), website
    if label:
        return label.capitalize(), website
    return "Untitled design", website


# ---------- formatting, as in the dataset ----------

def _font(f: MeasuredFont) -> dict:
    family = f.family or (f"similar to {f.similar_to[0]}" if f.similar_to else (f.category or "unknown"))
    out: dict[str, Any] = {"fontFamily": family}
    if f.size:
        out["fontSize"] = _px(round(f.size, 1))
    out["fontWeight"] = f.weight or 400
    ratio = (f.line_height / f.size) if f.line_height and f.size else NORMAL_LINE_HEIGHT
    out["lineHeight"] = float(round(ratio, 2))
    em = (f.letter_spacing / f.size) if f.letter_spacing and f.size else 0.0
    em = round(em, 3)
    out["letterSpacing"] = "0" if em == 0 else f"{em:g}em"
    return out


def _dom_elements(dom: Any) -> dict[str, MeasuredFont]:
    """nav / button text styles from the raw DomMeasured `elements` (our Measured keeps only
    display, heading, body, label, mono)."""
    if isinstance(dom, str):
        try:
            dom = json.loads(dom)
        except ValueError:
            return {}
    elements = dom.get("elements") if isinstance(dom, dict) else None
    if not isinstance(elements, dict):
        return {}
    from .measure import _dom_font  # the same checks as the DOM fonts

    out = {}
    for role in ("nav", "button"):
        if (font := _dom_font(elements.get(role))) is not None:
            out[role] = font
    return out


def _px(value: float) -> str:
    return f"{int(value)}px" if float(value).is_integer() else f"{value:g}px"


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.match(r"^\s*(-?\d+(?:\.\d+)?)", value)
        return float(match.group(1)) if match else None
    return None


def _line(value: Any) -> str:
    return " ".join(str(value).split())[:120]


def _contrast(a: str, b: str) -> float:
    def lum(h: str) -> float:
        rgb = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)
