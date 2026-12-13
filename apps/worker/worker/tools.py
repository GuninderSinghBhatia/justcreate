"""Color Tool and Font Tool: one image (or a region of it) in, exact colours and font look-alikes out.

    color_tool(image, region=None, k=8, dom=None) -> dict    # palette, roles, contrast, temperature, harmony
    font_tool(image, region=None, dom=None)       -> dict    # lines with boxes, roles, candidates, pairing

These are the same measurements the pipeline makes before the model writes a design.md
(measure.py → palette.py, fonts.py, font_match.py), exposed so the UI, the desktop app's API, the
MCP server and the extension can ask "what colours and which font is this?" of one picture.

Rules (COLOR_FONT_TOOLS.md §2, §3):
  - colours are exact pixel values (the most common real pixel of each cluster), never estimated;
  - DOM values from the extension (`dom`, a DomMeasured) win over pixels when they're given;
  - a font from pixels is never named: candidates are "similar to", and below FONT_MIN_CONFIDENCE
    only the category is returned.

Helpers for the panels: pick() (eyedropper), colour_info() (hex, RGB, HSL, OKLCH, Lab), contrast()
(WCAG grade of any two colours), merge_palettes() (one board palette from many), export() (CSS
variables, Tailwind, JSON tokens, Adobe .ase).
"""

from __future__ import annotations

import colorsys
import json
import math
import re
import struct
from typing import Any, Iterable

import numpy as np
from PIL import Image

from .palette import contrast_ratio, hex_to_rgb, srgb_to_lab, to_rgb

FONT_MIN_CONFIDENCE = 0.25  # below this a line or role gets its category only, no families
FONT_DISCLAIMER = "similar to, not identified: fonts can't be named from pixels"
MAX_SIDE = 8000  # px: larger images are refused (a screenshot of a very long page is ~1280 × 20000; crop it first)
MAX_PIXELS = 60_000_000
MIN_REGION = 4  # px per side
CHROMATIC = 20.0  # Lab C* above which a colour counts for temperature and harmony
DEDUPE_DE = 5.0  # merge_palettes: colours closer than this (CIE76) are one colour
GOOGLE_FONTS = "https://fonts.google.com/specimen/{}"
FONTSHARE = "https://www.fontshare.com/fonts/{}"


class ToolError(ValueError):
    """Bad input: shown to the caller as is."""


# ---------- input ----------

def load_image(data: bytes) -> Image.Image:
    """Bytes of a PNG / JPEG / WebP / GIF → RGB image; ToolError if it isn't one or is too big."""
    import io

    if not data:
        raise ToolError("no image")
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_PIXELS or max(img.size) > MAX_SIDE:
            raise ToolError(f"image too large ({img.width}×{img.height}); crop it to under {MAX_SIDE} px a side")
        img.load()
    except ToolError:
        raise
    except Exception as err:  # noqa: BLE001
        raise ToolError("not an image this tool can read (PNG, JPEG, WebP or GIF)") from err
    return to_rgb(img)


def crop_region(image: Image.Image, region: Iterable[float] | None) -> tuple[Image.Image, tuple[int, int]]:
    """The region [x0, y0, x1, y1] (image px, clamped to the image) and its top-left offset."""
    if region is None:
        return image, (0, 0)
    try:
        x0, y0, x1, y1 = (int(round(float(v))) for v in region)
    except (TypeError, ValueError) as err:
        raise ToolError("region must be [x0, y0, x1, y1]") from err
    x0, x1 = sorted((max(0, min(image.width, x0)), max(0, min(image.width, x1))))
    y0, y1 = sorted((max(0, min(image.height, y0)), max(0, min(image.height, y1))))
    if x1 - x0 < MIN_REGION or y1 - y0 < MIN_REGION:
        raise ToolError(f"region is smaller than {MIN_REGION}×{MIN_REGION} px")
    return image.crop((x0, y0, x1, y1)), (x0, y0)


# ---------- colour maths ----------

def _hex(rgb: Iterable[int]) -> str:
    r, g, b = (int(v) for v in rgb)
    return f"#{r:02x}{g:02x}{b:02x}"


def oklch(rgb: Iterable[int]) -> tuple[float, float, float]:
    """sRGB 0–255 → OKLCH (L 0–1, C, h degrees), Björn Ottosson's OKLab."""
    lin = [((c / 255) / 12.92) if c / 255 <= 0.04045 else (((c / 255) + 0.055) / 1.055) ** 2.4 for c in rgb]
    r, g, b = lin
    l_ = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m_ = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s_ = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l_, m_, s_ = (math.copysign(abs(v) ** (1 / 3), v) for v in (l_, m_, s_))
    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    bb = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    C = math.hypot(a, bb)
    h = math.degrees(math.atan2(bb, a)) % 360 if C > 1e-4 else 0.0
    return round(L, 4), round(C, 4), round(h, 1)


def colour_info(value: str | Iterable[int]) -> dict:
    """One colour in every notation the panels show."""
    rgb = hex_to_rgb(value) if isinstance(value, str) else tuple(int(v) for v in value)
    h, l, s = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
    L, C, hue = oklch(rgb)
    lab = srgb_to_lab(np.array(rgb, dtype=float))
    return {
        "hex": _hex(rgb),
        "rgb": list(rgb),
        "hsl": [round(h * 360), round(s * 100), round(l * 100)],
        "oklch": [L, C, hue],
        "lab": [round(float(v), 2) for v in lab],
        "css": {"rgb": f"rgb({rgb[0]} {rgb[1]} {rgb[2]})",
                "hsl": f"hsl({round(h * 360)} {round(s * 100)}% {round(l * 100)}%)",
                "oklch": f"oklch({L * 100:.1f}% {C:.3f} {hue:.1f})"},
    }


def wcag(ratio: float) -> str:
    return "AAA" if ratio >= 7 else "AA" if ratio >= 4.5 else "AA large" if ratio >= 3 else "fail"


def contrast(a: str, b: str) -> dict:
    """WCAG contrast of two colours (any order)."""
    for v in (a, b):
        if not isinstance(v, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", v.strip()):
            raise ToolError("colours must be #rrggbb")
    a, b = ("#" + v.strip().lstrip("#").lower() for v in (a, b))
    ratio = round(contrast_ratio(a, b), 2)
    return {"a": a, "b": b, "ratio": ratio, "wcag": wcag(ratio),
            "normal_text": {"AA": ratio >= 4.5, "AAA": ratio >= 7},
            "large_text": {"AA": ratio >= 3, "AAA": ratio >= 4.5}, "ui": {"AA": ratio >= 3}}


def delta_e(a: str, b: str) -> float:
    """CIE76 ΔE between two hex colours."""
    la, lb = srgb_to_lab(np.array([hex_to_rgb(a), hex_to_rgb(b)], dtype=float))
    return float(np.linalg.norm(la - lb))


def _lch(hex_: str) -> tuple[float, float, float]:
    """Lab lightness and chroma (perceptual: what counts as "coloured"), and the HSL hue: harmony and
    temperature are read on the colour wheel designers use, where complements sit 180° apart (on
    Lab's hue circle blue and orange are only ~135° apart)."""
    rgb = hex_to_rgb(hex_)
    L, a, b = srgb_to_lab(np.array(rgb, dtype=float))
    hue = colorsys.rgb_to_hls(*(c / 255 for c in rgb))[0] * 360
    return float(L), float(math.hypot(a, b)), float(hue)


def temperature(palette: list[dict]) -> str:
    """warm | cool | mixed | neutral, from the share-weighted hue of the chromatic colours. Reds,
    oranges, yellows (HSL hue ≤ 70° or ≥ 330°) are warm; greens through violets cool."""
    warm = cool = 0.0
    for sw in palette:
        _, c, h = _lch(sw["hex"])
        if c < CHROMATIC:
            continue
        w = sw["pct"] * min(1.0, c / 60)
        if h <= 70 or h >= 330:
            warm += w
        else:
            cool += w
    if warm + cool < 3.0:  # under 3% of the image in colour at all
        return "neutral"
    if warm >= 1.5 * cool:
        return "warm"
    if cool >= 1.5 * warm:
        return "cool"
    return "mixed"


def harmony(palette: list[dict]) -> list[str]:
    """Harmony tags of the chromatic colours (≥ 1% of the image): neutral, monochrome, analogous,
    complementary, triadic. Hues within 25° count as one."""
    hues: list[float] = []
    for sw in palette:
        _, c, h = _lch(sw["hex"])
        if c >= CHROMATIC and sw["pct"] >= 1.0 and all(_hue_gap(h, x) > 25 for x in hues):
            hues.append(h)
    if not hues:
        return ["neutral"]
    if len(hues) == 1:
        return ["monochrome"]
    tags = []
    gaps = [_hue_gap(a, b) for i, a in enumerate(hues) for b in hues[i + 1:]]
    if max(gaps) <= 70:
        tags.append("analogous")
    if any(abs(g - 180) <= 30 for g in gaps):
        tags.append("complementary")
    if len(hues) >= 3 and any(all(abs(_hue_gap(x, y) - 120) <= 25 for x, y in ((a, b), (b, c), (a, c)))
                              for i, a in enumerate(hues) for j, b in enumerate(hues[i + 1:], i + 1) for c in hues[j + 1:]):
        tags.append("triadic")
    return tags or ["mixed"]


def _hue_gap(a: float, b: float) -> float:
    d = abs(a - b) % 360
    return min(d, 360 - d)


# ---------- Color Tool ----------

def pick(image: Image.Image, x: float, y: float, radius: int = 0) -> dict:
    """Eyedropper: the exact pixel at (x, y), or the most common colour within `radius` px."""
    xi, yi = int(x), int(y)
    if not (0 <= xi < image.width and 0 <= yi < image.height):
        raise ToolError("point is outside the image")
    if radius <= 0:
        return colour_info(to_rgb(image).getpixel((xi, yi)))
    r = min(int(radius), 50)
    px = np.asarray(to_rgb(image).crop((max(0, xi - r), max(0, yi - r), xi + r + 1, yi + r + 1))).reshape(-1, 3)
    values, counts = np.unique(px, axis=0, return_counts=True)
    return colour_info(values[counts.argmax()])


def _cta_from_boxes(image: Image.Image, boxes: list[tuple[int, int, int, int]], canvas: str) -> str | None:
    """A call-to-action colour: the most-used saturated background behind text (a filled button)."""
    from .palette import _cluster, chroma

    rgb_img = to_rgb(image)
    canvas_lab = srgb_to_lab(np.array(hex_to_rgb(canvas), dtype=float))
    votes: dict[str, float] = {}
    for x0, y0, x1, y1 in boxes:
        pad = max(2, (y1 - y0) // 2)  # buttons are wider than their label
        crop = rgb_img.crop((max(0, x0 - pad), max(0, y0 - pad), min(rgb_img.width, x1 + pad), min(rgb_img.height, y1 + pad)))
        if crop.width < 8 or crop.height < 8 or crop.height > 160:
            continue
        px = np.asarray(crop, dtype=np.uint8).reshape(-1, 3)
        clusters = _cluster(px, srgb_to_lab(px), 3)
        if not clusters:
            continue
        bg_hex, share, bg_lab = clusters[0]
        if share < 0.45 or chroma(bg_lab) < 25 or np.linalg.norm(bg_lab - canvas_lab) < 15:
            continue
        votes[bg_hex] = votes.get(bg_hex, 0.0) + crop.width * crop.height
    return max(votes, key=votes.get) if votes else None


def color_tool(image: Image.Image, region: Iterable[float] | None = None, k: int = 8, dom: Any = None,
               text_boxes: list[tuple[int, int, int, int]] | None = None) -> dict:
    """Palette, roles, contrast, temperature and harmony of an image or a region of it.

    k: palette size (1–16). dom: the extension's DomMeasured for the same view; its roles are exact
    and replace the pixel roles. text_boxes: OCR boxes in image px (run OCR when None and it is
    installed): make ink and cta far more reliable."""
    from . import measure
    from .palette import measure_colors_image

    k = max(1, min(int(k), 16))
    img, (ox, oy) = crop_region(to_rgb(image), region)
    if text_boxes is None and measure.ocr_available():
        from .fonts import read_text

        text_boxes = [line.box for line in read_text(img)]
    elif text_boxes and (ox or oy):
        text_boxes = [(x0 - ox, y0 - oy, x1 - ox, y1 - oy) for x0, y0, x1, y1 in text_boxes]
    measured = measure_colors_image(img, text_boxes or None, k=k)

    roles = dict(measured.colors)
    if text_boxes and "canvas" in roles and (cta := _cta_from_boxes(img, text_boxes, roles["canvas"])):
        roles["cta"] = cta
    source, confidence = "pixels", measured.confidence
    if dom is not None and (m := measure.from_dom(dom)) is not None and m.colors:
        roles = {**{r: h for r, h in roles.items() if r == "accent"}, **m.colors}
        source, confidence = "dom", m.confidence.get("colors", 0.9)

    by_hex = {h: r for r, h in roles.items()}
    palette = []
    for sw in measured.palette[:k]:
        info = colour_info(sw.hex)
        palette.append({"hex": sw.hex, "pct": round(sw.share * 100, 1), "role": by_hex.get(sw.hex),
                        "rgb": info["rgb"], "hsl": info["hsl"], "oklch": info["oklch"]})
    pairs = [("ink", "canvas"), ("ink", "surface"), ("heading", "canvas"), ("muted", "canvas"),
             ("cta_text", "cta"), ("link", "canvas"), ("accent", "canvas"), ("cta", "canvas")]
    contrasts = []
    for a, b in pairs:
        if a in roles and b in roles and roles[a] != roles[b]:
            ratio = round(contrast_ratio(roles[a], roles[b]), 2)
            contrasts.append({"pair": f"{a}/{b}", "ratio": ratio, "wcag": wcag(ratio)})
    return {
        "tool": "color",
        "source": source,
        "region": None if region is None else [ox, oy, ox + img.width, oy + img.height],
        "size": [img.width, img.height],
        "palette": palette,
        "roles": roles,
        "contrast": contrasts,
        "temperature": temperature(palette),
        "harmony": harmony(palette),
        "mode": "dark" if "canvas" in roles and _lch(roles["canvas"])[0] < 50 else "light",
        "confidence": round(float(confidence), 2),
    }


def merge_palettes(palettes: list[list[dict]], k: int = 12, dedupe_de: float = DEDUPE_DE) -> list[dict]:
    """One board palette from many references' palettes ([{hex, pct}] each, e.g. color_tool's).

    Colours closer than `dedupe_de` merge into the most used one. Ranked by how many references use
    the colour, then by mean share: a colour on every reference beats one that covers one image."""
    merged: list[dict] = []
    for palette in palettes:
        seen_here: set[int] = set()
        for sw in palette or []:
            hex_ = str(sw.get("hex", "")).lower()
            if not re.fullmatch(r"#[0-9a-f]{6}", hex_):
                continue
            pct = float(sw.get("pct", sw.get("share", 0) * 100) or 0)
            lab = srgb_to_lab(np.array(hex_to_rgb(hex_), dtype=float))
            idx = next((i for i, m in enumerate(merged) if np.linalg.norm(m["_lab"] - lab) < dedupe_de), None)
            if idx is None:
                merged.append({"hex": hex_, "_lab": lab, "_pct": pct, "_best": pct, "refs": 0, "_total": 0.0})
                idx = len(merged) - 1
            m = merged[idx]
            if pct > m["_best"]:  # the most-used variant names the colour
                m["hex"], m["_best"] = hex_, pct
            m["_total"] += pct
            if idx not in seen_here:
                m["refs"] += 1
                seen_here.add(idx)
    n = max(1, len(palettes))
    out = [{"hex": m["hex"], "refs": m["refs"], "pct": round(m["_total"] / n, 1)} for m in merged]
    out.sort(key=lambda m: (-m["refs"], -m["pct"]))
    return out[:k]


# ---------- export ----------

def _token(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "color"


def export(roles: dict[str, str], palette: list[dict] | None = None, fmt: str = "css") -> str | bytes:
    """css | tailwind | json | ase. Roles become named tokens, the rest palette-1, palette-2, …"""
    tokens: dict[str, str] = {}
    for role, hex_ in (roles or {}).items():
        tokens[_token(role)] = hex_
    used = set(tokens.values())
    for i, sw in enumerate([s for s in (palette or []) if s.get("hex") not in used], 1):
        tokens[f"palette-{i}"] = sw["hex"]
    for name, hex_ in tokens.items():
        if not re.fullmatch(r"#[0-9a-f]{6}", str(hex_).lower()):
            raise ToolError(f"{name}: not a #rrggbb colour")
    if fmt == "css":
        return ":root {\n" + "".join(f"  --color-{n}: {h};\n" for n, h in tokens.items()) + "}\n"
    if fmt == "tailwind":
        body = "".join(f"        '{n}': '{h}',\n" for n, h in tokens.items())
        return ("// tailwind.config.js\nmodule.exports = {\n  theme: {\n    extend: {\n      colors: {\n"
                + body + "      },\n    },\n  },\n};\n")
    if fmt == "json":  # W3C design tokens format
        return json.dumps({"color": {n: {"$type": "color", "$value": h} for n, h in tokens.items()}}, indent=2)
    if fmt == "ase":
        return _ase(tokens)
    raise ToolError("format must be css, tailwind, json or ase")


def _ase(tokens: dict[str, str]) -> bytes:
    """Adobe Swatch Exchange 1.0: global RGB swatches."""
    blocks = b""
    for name, hex_ in tokens.items():
        r, g, b = (c / 255 for c in hex_to_rgb(hex_))
        title = (name + "\0").encode("utf-16-be")
        body = struct.pack(">H", len(name) + 1) + title + b"RGB " + struct.pack(">fffH", r, g, b, 0)
        blocks += struct.pack(">HI", 0x0001, len(body)) + body
    return b"ASEF" + struct.pack(">HHI", 1, 0, len(tokens)) + blocks


# ---------- Font Tool ----------

def _candidates(similar: list, category: str, confidence: float) -> list[dict]:
    if confidence < FONT_MIN_CONFIDENCE:
        return []
    from . import font_match

    out = []
    for s in similar:
        family, score = (s.family, s.score) if hasattr(s, "family") else s
        system = family in font_match.SYSTEM_FONTS
        url = (None if system else FONTSHARE.format(family.lower().replace(" ", "-")) if family in font_match.FONTSHARE
               else GOOGLE_FONTS.format(family.replace(" ", "+")))
        out.append({"family": family, "score": round(float(score), 2), "system": system,
                    "source": "system" if system else "fontshare" if family in font_match.FONTSHARE else "google",
                    "url": url,
                    "css": css_snippet(family, category)})
    return out


GENERIC = {"serif": "serif", "mono": "monospace", "display": "sans-serif", "geometric sans": "sans-serif",
           "grotesk": "sans-serif"}


def css_snippet(family: str, category: str | None) -> str:
    return f"font-family: \"{family}\", {GENERIC.get(category or '', 'sans-serif')};"


def font_tool(image: Image.Image, region: Iterable[float] | None = None, dom: Any = None,
              stage_b: bool | None = None) -> dict:
    """Text lines with boxes, roles and look-alike fonts, one summary per role, and a pairing.

    dom: the extension's DomMeasured for the same view: its families are the real, named fonts and
    replace the pixel guesses per role (lines still come from OCR)."""
    from . import font_match, fonts, measure

    if not measure.ocr_available():
        raise ToolError("text reading (OCR) isn't installed in this build, so fonts can't be read from pixels")
    img, (ox, oy) = crop_region(to_rgb(image), region)
    refs = fonts.references()
    measured = fonts.measure_lines(img, None, refs)
    use_b = stage_b if stage_b is not None else fonts.stage_b_enabled()

    lines_out = []
    for m in sorted(measured, key=lambda m: (m.box[1], m.box[0]))[:fonts.MAX_LINES]:
        g = fonts.guess_with_crops([m], refs, stage_b=use_b)
        if g is None:
            continue
        x0, y0, x1, y1 = m.box
        lines_out.append({
            "text": m.text, "role": m.role, "bbox": [x0 + ox, y0 + oy, x1 + ox, y1 + oy],
            "category": g.category, "size_px": g.size, "weight": g.weight,
            "candidates": _candidates(g.similar_to, g.category, g.confidence),
            "confidence": g.confidence,
        })

    roles: dict[str, dict] = {}
    groups: dict[str, list] = {}
    for m in measured:
        groups.setdefault(m.role, []).append(m)
    for role in ("display", "heading", "body", "label", "mono"):
        if role in groups and (g := fonts.guess_with_crops(groups[role], refs, stage_b=use_b)):
            roles[role] = {"category": g.category, "category_confidence": g.category_confidence,
                           "size_px": g.size, "weight": g.weight, "confidence": g.confidence,
                           "candidates": _candidates(g.similar_to, g.category, g.confidence), "sample": g.sample,
                           "from": "pixels"}

    if dom is not None and (dm := measure.from_dom(dom)) is not None:
        for role, f in dm.fonts.items():
            if f.family:
                roles[role] = {**roles.get(role, {}), "family": f.family, "size_px": f.size, "weight": f.weight,
                               "confidence": 1.0, "from": "dom",
                               "css": css_snippet(f.family, roles.get(role, {}).get("category"))}

    def top(role: str) -> str | None:
        r = roles.get(role)
        if not r:
            return None
        if r.get("family"):
            return r["family"]
        return r["candidates"][0]["family"] if r.get("candidates") else None

    display = top("display") or top("heading")
    body = top("body") or top("label")
    conf = [r["confidence"] for r in roles.values()]
    named = any(r.get("from") == "dom" for r in roles.values())
    return {
        "tool": "font",
        "source": "dom" if named else "pixels",
        "stage_b": bool(use_b),
        "region": None if region is None else [ox, oy, ox + img.width, oy + img.height],
        "size": [img.width, img.height],
        "lines": lines_out,
        "roles": roles,
        "pairing": {"display": display, "body": body},
        "confidence": round(float(np.mean(conf)), 2) if conf else 0.0,
        "disclaimer": None if named else FONT_DISCLAIMER,
        "fonts_available": font_match.available(),
    }
