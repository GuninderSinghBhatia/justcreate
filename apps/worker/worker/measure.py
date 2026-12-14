"""measure(): exact design values for one reference, measured by code, before any model call.

    m = measure(image, dom=ref_metadata.get("measured"))    # Measured | None
    prompt += prompt_block(m)                               # the model copies these, never re-estimates

Two inputs (spec §3.14):
  dom     what the browser extension read from the live page (apps/extension/lib/measure, version 1):
          computed colours by role, the font each role really renders, radii and spacing scales.
          Exact; preferred whenever it is there.
  pixels  the image alone: palette.measure_colors_image (Lab k-means, roles, contrast) and
          fonts.measure_fonts_image (OCR → letterforms → category + "similar to" Google Fonts).
          Colours are exact pixel values; fonts never carry a name, only look-alikes.

Either way the result is one `Measured`: {source, colors{role: hex}, fonts{role: {family, size,
weight}}, rounded, spacing, confidence}. DOM data arrives from the user's own browser through a
user-writable field, so it is parsed defensively: anything malformed is dropped, field by field,
and text that ends up in a prompt is cut to a plain one-line name.
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any, Literal

from PIL import Image
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

VERSION = 1
DOM_VERSION = 1  # MEASURED_VERSION in apps/extension/lib/measure/types.ts
HEX = re.compile(r"^#[0-9a-f]{6}([0-9a-f]{2})?$")
# The extension's roles (ColorRole); "ctaText" is written cta_text here. Pixels add "accent".
DOM_COLOR_ROLES = {"canvas": "canvas", "ink": "ink", "heading": "heading", "muted": "muted", "cta": "cta",
                   "ctaText": "cta_text", "link": "link", "surface": "surface", "border": "border"}
COLOR_ORDER = ("canvas", "surface", "ink", "heading", "muted", "cta", "cta_text", "link", "accent", "border")
FONT_ROLES = ("display", "heading", "body", "label", "mono")
FULL_RADIUS = 9999  # a pill or circle (the extension's FULL_RADIUS)
SCALE_KEY = re.compile(r"^[a-z0-9-]{1,12}$")
CSS_VAR = re.compile(r"^--[A-Za-z0-9_-]{1,60}$")
FAMILY_CHARS = re.compile(r"[^\w \-.&+'()]", re.UNICODE)
MAX_PALETTE = 12
MAX_VARIABLES = 24
PROMPT_PALETTE = 8
PROMPT_VARIABLES = 12


class MeasuredFont(BaseModel):
    family: str | None = Field(default=None, description="The font really rendered (DOM only); None from pixels")
    similar_to: list[str] = Field(default_factory=list, description="Pixels: nearest Google Fonts, look-alikes, never a claim")
    category: str | None = Field(default=None, description="Pixels: serif | geometric sans | grotesk | mono | display")
    size: float | None = Field(default=None, description="px (see Measured.units)")
    weight: int | None = None
    line_height: float | None = Field(default=None, description="px; None = normal")
    letter_spacing: float | None = Field(default=None, description="px")
    confidence: float | None = Field(default=None, description="Pixels: how sure the guess is")


class Swatch(BaseModel):
    hex: str
    share: float


class Measured(BaseModel):
    version: int = VERSION
    source: Literal["dom", "pixels"]
    scope: str = Field(description="dom: viewport | region | page; pixels: image")
    units: Literal["css px", "image px"] = Field(
        description="Lengths: CSS px from the DOM; image px (CSS px × device pixel ratio) from pixels")
    colors: dict[str, str] = Field(default_factory=dict, description="role → #rrggbb")
    palette: list[Swatch] = Field(default_factory=list)
    contrast: dict[str, float] = Field(default_factory=dict, description="'ink/canvas' → WCAG ratio")
    fonts: dict[str, MeasuredFont] = Field(default_factory=dict, description="display, heading, body, label, mono")
    type_scale: list[float] = Field(default_factory=list, description="Font sizes in use, largest first")
    rounded: dict[str, float] = Field(default_factory=dict, description="Named radius scale, px (9999 = full)")
    radii: dict[str, float] = Field(default_factory=dict, description="button / card / input / image → px")
    spacing: dict[str, float] = Field(default_factory=dict, description="Named spacing scale, px")
    spacing_base: int | None = None
    css_variables: dict[str, str] = Field(default_factory=dict)
    confidence: dict[str, float] = Field(default_factory=dict, description="0–1 per group: colors, fonts, shape")


# ---------- entry point ----------

def measure(image: Image.Image | None, dom: Any = None, *, fonts: bool = True) -> Measured | None:
    """DOM data when it is usable, otherwise the image's pixels; None when there's neither.
    `fonts=False` skips OCR (the slow part: seconds per image on a CPU). Never raises: measuring
    is best effort and must not cost the reference its analysis."""
    try:
        if dom is not None:
            m = from_dom(dom)
            if m is not None:
                return m
            log.info("measured DOM data unusable: measuring the pixels instead")
        if image is not None:
            return from_pixels(image, fonts=fonts)
    except Exception as err:  # noqa: BLE001
        log.warning("measuring failed: %s", str(err)[:200])
    return None


# ---------- input A: the extension's DOM measurements ----------

def from_dom(raw: Any) -> Measured | None:
    """The extension's DomMeasured (version 1) → Measured, or None when it isn't one. Bad fields
    are dropped one by one, so a page with one odd value still keeps the rest."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict) or raw.get("source") != "dom" or raw.get("version") != DOM_VERSION:
        return None
    colors = {DOM_COLOR_ROLES[k]: h for k, v in _dict(raw.get("colors")).items()
              if k in DOM_COLOR_ROLES and (h := _hex(v, alpha=False))}
    palette = []
    for p in _list(raw.get("palette"))[:MAX_PALETTE]:
        if isinstance(p, dict) and (h := _hex(p.get("hex"), alpha=False)) and (s := _num(p.get("share"), 0, 1)) is not None:
            palette.append(Swatch(hex=h, share=round(s, 4)))
    fonts = {}
    for role, f in _dict(raw.get("fonts")).items():
        if role in FONT_ROLES and (font := _dom_font(f)):
            fonts[role] = font
    contrast = {}
    for key, pair in (("inkOnCanvas", "ink/canvas"), ("ctaTextOnCta", "cta_text/cta"), ("linkOnCanvas", "link/canvas")):
        if (r := _num(_dict(raw.get("contrast")).get(key), 1, 21)) is not None:
            contrast[pair] = round(r, 2)
    variables = {}
    for name, value in list(_dict(raw.get("cssVariables")).items())[:MAX_VARIABLES]:
        if isinstance(name, str) and CSS_VAR.match(name) and (h := _hex(value, alpha=True)):
            variables[name] = h
    base = raw.get("spacingBase")
    conf = _dict(raw.get("confidence"))
    return Measured(
        source="dom",
        scope=raw.get("scope") if raw.get("scope") in ("viewport", "region", "page") else "viewport",
        units="css px",
        colors=_ordered(colors),
        palette=palette,
        contrast=contrast,
        fonts=fonts,
        type_scale=[v for x in _list(raw.get("typeScale"))[:16] if (v := _px(x, 1, 1000)) is not None],
        rounded=_scale(raw.get("rounded"), radius=True),
        radii={k: v for k, x in _dict(raw.get("radii")).items()
               if k in ("button", "card", "input", "image") and (v := _radius(x)) is not None},
        spacing=_scale(raw.get("spacing")),
        spacing_base=base if base in (4, 8) else None,
        css_variables=variables,
        confidence={k: round(v, 2) for k in ("colors", "fonts", "shape") if (v := _num(conf.get(k), 0, 1)) is not None},
    )


def _dom_font(f: Any) -> MeasuredFont | None:
    if not isinstance(f, dict):
        return None
    family = clean_family(f.get("family"))
    size = _px(f.get("size"), 1, 1000)
    if not family or size is None:
        return None
    weight = _num(f.get("weight"), 1, 1000)
    return MeasuredFont(family=family, size=size, weight=int(round(weight)) if weight is not None else None,
                        line_height=_px(f.get("lineHeight"), 1, 2000),
                        letter_spacing=_px(f.get("letterSpacing"), -100, 100))


def clean_family(value: Any) -> str | None:
    """A font family name as plain text: quotes and anything that isn't part of a name removed,
    one line, at most 60 characters. It goes into prompts verbatim."""
    if not isinstance(value, str):
        return None
    name = FAMILY_CHARS.sub("", value.replace('"', "").replace("'", "")).strip()
    name = re.sub(r"\s+", " ", name)[:60].strip()
    return name or None


# ---------- input B: pixels ----------

_ocr_available: bool | None = None


def ocr_available() -> bool:
    """True when rapidocr loads (bundled in the desktop app; a dev install may lack its native parts)."""
    global _ocr_available
    if _ocr_available is None:
        try:
            import rapidocr  # noqa: F401
            _ocr_available = True
        except Exception:  # noqa: BLE001 - missing, or its native parts fail to load
            _ocr_available = False
    return _ocr_available


def from_pixels(image: Image.Image, *, fonts: bool = True) -> Measured:
    from .palette import measure_colors_image

    lines = []
    if fonts and ocr_available():
        from .fonts import read_text

        lines = read_text(image)
    colors = measure_colors_image(image, [line.box for line in lines] or None)
    found: dict[str, MeasuredFont] = {}
    font_conf = 0.0
    if lines:
        from .fonts import measure_fonts_image

        measured = measure_fonts_image(image, lines)
        font_conf = measured.confidence
        for role, g in measured.fonts.items():
            found[role] = MeasuredFont(similar_to=[s.family for s in g.similar_to], category=g.category,
                                       size=float(g.size), weight=g.weight, confidence=round(g.confidence, 2))
    return Measured(
        source="pixels",
        scope="image",
        units="image px",
        colors=_ordered(colors.colors),
        palette=[Swatch(hex=s.hex, share=s.share) for s in colors.palette[:MAX_PALETTE]],
        contrast={c.pair: c.ratio for c in colors.contrast},
        fonts={r: found[r] for r in FONT_ROLES if r in found},
        type_scale=sorted({f.size for f in found.values() if f.size}, reverse=True),
        confidence={"colors": colors.confidence, "fonts": round(font_conf, 2), "shape": 0.0},
    )


# ---------- for prompts ----------

def prompt_json(m: Measured | dict | None) -> str:
    """Compact JSON of what the model needs: empty groups and long tails left out."""
    m = _model(m)
    if m is None:
        return ""
    data = m.model_dump(exclude_defaults=False)
    data["palette"] = data["palette"][:PROMPT_PALETTE]
    data["css_variables"] = dict(list(data["css_variables"].items())[:PROMPT_VARIABLES])
    data["fonts"] = {r: {k: v for k, v in f.items() if v not in (None, [])} for r, f in data["fonts"].items()}
    data = {k: v for k, v in data.items() if v not in (None, {}, [])}
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


RULES = ("These values were measured by code, not guessed: copy hex codes, font families, px sizes, weights, "
         "radii and spacing exactly as given, never re-estimate them from the picture. A font with `family` is "
         "the font actually rendered; `similar_to` fonts are look-alikes only (write \"similar to …\", never claim "
         "them). Lengths are in `units`: image px are CSS px × the screen's pixel ratio.")


def prompt_block(m: Measured | dict | None) -> str:
    """The text that goes into a model's prompt, or "" when nothing was measured."""
    body = prompt_json(m)
    if not body:
        return ""
    where = "the page's live DOM" if _model(m).source == "dom" else "the image's pixels"
    return f"Measured design values (exact, from {where}):\n{body}\n{RULES}"


def summary(m: Measured | dict | None) -> str:
    """One short line for a reference list: the roles, fonts and shape values."""
    m = _model(m)
    if m is None:
        return ""
    parts = []
    if m.colors:
        parts.append("colours " + ", ".join(f"{r} {h}" for r, h in m.colors.items()))
    fonts = []
    for role, f in m.fonts.items():
        name = f'"{f.family}"' if f.family else ("similar to " + "/".join(f.similar_to[:2]) if f.similar_to else f.category or "?")
        size = f" {_fmt(f.size)}px" if f.size else ""
        weight = f"/{f.weight}" if f.weight else ""
        fonts.append(f"{role} {name}{size}{weight}")
    if fonts:
        parts.append("fonts " + ", ".join(fonts))
    if m.radii:
        parts.append("radius " + ", ".join(f"{k} {_fmt(v)}" for k, v in m.radii.items()))
    elif m.rounded:
        parts.append("radius scale " + " ".join(_fmt(v) for v in m.rounded.values()))
    if m.spacing:
        parts.append("spacing " + " ".join(_fmt(v) for v in m.spacing.values()) + (f" (base {m.spacing_base})" if m.spacing_base else ""))
    return f"[{m.source}, {m.units}] " + "; ".join(parts)


def font_families(m: Measured | dict | None) -> list[str]:
    """The real font names in a DOM measurement (display first), for the analysis' font list."""
    m = _model(m)
    if m is None or m.source != "dom":
        return []
    return list(dict.fromkeys(f.family for f in m.fonts.values() if f.family))


def parse(value: Any) -> Measured | None:
    """A stored Measured (dict or JSON) back into the model; None if it isn't one."""
    return _model(value)


# ---------- helpers ----------

def _model(m: Measured | dict | str | None) -> Measured | None:
    if m is None or isinstance(m, Measured):
        return m
    try:
        return Measured.model_validate_json(m) if isinstance(m, str) else Measured.model_validate(m)
    except Exception:  # noqa: BLE001
        return None


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _num(v: Any, lo: float, hi: float) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        return None
    return float(v)


def _px(v: Any, lo: float, hi: float) -> float | None:
    n = _num(v, lo, hi)
    return None if n is None else round(n, 2)


def _radius(v: Any) -> float | None:
    return _px(v, 0, FULL_RADIUS)


def _hex(v: Any, alpha: bool) -> str | None:
    if not isinstance(v, str):
        return None
    h = v.strip().lower()
    if not HEX.match(h) or (len(h) == 9 and not alpha):
        return None
    return h


def _scale(raw: Any, radius: bool = False) -> dict[str, float]:
    out = {}
    for k, v in list(_dict(raw).items())[:12]:
        n = _radius(v) if radius else _px(v, 0, 2000)
        if isinstance(k, str) and SCALE_KEY.match(k) and n is not None:
            out[k] = n
    return out


def _ordered(colors: dict[str, str]) -> dict[str, str]:
    return {r: colors[r] for r in COLOR_ORDER if r in colors}


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"
