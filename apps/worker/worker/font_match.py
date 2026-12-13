"""Font Tool, Stage B: render the text that was read in each candidate font and compare the pictures.

Stage A (fonts.py) measures letterforms (stem, contrast, serifs, counters, pitch) and returns the
nearest Google Fonts. That is good at the category and weak at the family: many sans faces measure
alike. Stage B looks at the whole word shape instead. For one text line it:

  1. takes the crop's ink coverage (fonts.ink_coverage: anti-aliasing kept, light-on-dark works),
     trims it to the ink and scales it to STRIP_HEIGHT px high;
  2. renders the same text (what OCR read) in each candidate font, at the nearest weights the
     font has, and normalises that the same way;
  3. scores each render: normalised cross-correlation of the two strips once the render is
     stretched to the crop's width (absorbs letter-spacing), times a penalty for how much it had
     to be stretched (width per height is itself a strong cue to the face).

No model to train or ship: the "index" is the font files. Candidates are Stage A's top families
plus the system fonts installed on this machine (Segoe UI, Arial, Georgia, …), which websites use a
lot and which Google Fonts doesn't have. Without font files (a fresh desktop install with no
cache) Stage B is skipped and Stage A's answer stands.

Font files: Google Fonts TTFs in FONT_DIR (default ~/.cache/justcreate/google-fonts, filled by
tools/build_font_refs.py, named Family_Name-<weight>.ttf), system fonts from the OS font folder.
Nothing is copied or shipped; files are only read to render a few words.

A match is still only "similar to": two fonts that render the same text alike are look-alikes,
and the page may use a commercial face we don't have at all.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("worker.font_match")

STRIP_HEIGHT = 32  # px: both strips are scaled to this height before comparing
RENDER_SIZE = 72  # px: candidates are rendered this big, then scaled down like the crop
MIN_INK_HEIGHT = 7  # px: a smaller crop has too little shape for this to mean anything
WIDTH_SIGMA = 0.07  # log-width difference at which the width penalty is e^-0.5
MAX_TEXT = 70  # longer lines are skipped: they add render time, not information
MIN_TEXT = 4
WEIGHTS = (300, 400, 500, 700, 900)
A_WEIGHT = float(os.environ.get("FONT_A_WEIGHT", "0.25"))  # Stage A's share of the final score

# System fonts: family → (category, {weight: file names to try, any OS}). Only the ones found are used.
SYSTEM_FONTS: dict[str, tuple[str, dict[int, tuple[str, ...]]]] = {
    "Segoe UI": ("grotesk", {300: ("segoeuil.ttf",), 400: ("segoeui.ttf",), 600: ("seguisb.ttf",),
                             700: ("segoeuib.ttf",), 900: ("seguibl.ttf",)}),
    "Arial": ("grotesk", {400: ("arial.ttf", "Arial.ttf"), 700: ("arialbd.ttf", "Arial Bold.ttf")}),
    "Helvetica": ("grotesk", {400: ("Helvetica.ttc",)}),
    "Verdana": ("grotesk", {400: ("verdana.ttf", "Verdana.ttf"), 700: ("verdanab.ttf", "Verdana Bold.ttf")}),
    "Tahoma": ("grotesk", {400: ("tahoma.ttf", "Tahoma.ttf"), 700: ("tahomabd.ttf", "Tahoma Bold.ttf")}),
    "Trebuchet MS": ("grotesk", {400: ("trebuc.ttf", "Trebuchet MS.ttf"), 700: ("trebucbd.ttf",)}),
    "Calibri": ("grotesk", {300: ("calibril.ttf",), 400: ("calibri.ttf",), 700: ("calibrib.ttf",)}),
    "Times New Roman": ("serif", {400: ("times.ttf", "Times New Roman.ttf"), 700: ("timesbd.ttf",)}),
    "Georgia": ("serif", {400: ("georgia.ttf", "Georgia.ttf"), 700: ("georgiab.ttf", "Georgia Bold.ttf")}),
    "Consolas": ("mono", {400: ("consola.ttf",), 700: ("consolab.ttf",)}),
    "Courier New": ("mono", {400: ("cour.ttf", "Courier New.ttf"), 700: ("courbd.ttf",)}),
}


# Fontshare families (free ITF licence) popular on the web and missing from Google Fonts: family →
# category. Files come from tools/fetch_fontshare.py into <font_dir>/fontshare; absent ones are skipped.
FONTSHARE: dict[str, str] = {
    "Satoshi": "geometric sans", "General Sans": "grotesk", "Cabinet Grotesk": "grotesk", "Switzer": "grotesk",
    "Supreme": "grotesk", "Clash Grotesk": "grotesk", "Clash Display": "display", "Chillax": "display",
    "Erode": "serif", "Sentient": "serif", "Zodiak": "serif", "Gambetta": "serif",
}
FONTSHARE_WEIGHTS = (300, 400, 500, 600, 700, 900)


def font_dir() -> Path:
    return Path(os.environ.get("FONT_DIR") or Path.home() / ".cache" / "justcreate" / "google-fonts")


def _system_dirs() -> list[Path]:
    if sys.platform == "win32":
        return [Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Fonts"]
    if sys.platform == "darwin":
        return [Path("/System/Library/Fonts"), Path("/System/Library/Fonts/Supplemental"), Path("/Library/Fonts")]
    return [Path("/usr/share/fonts/truetype/msttcorefonts"), Path("/usr/share/fonts/truetype")]


@functools.lru_cache(maxsize=1)
def system_fonts() -> dict[str, tuple[str, dict[int, Path]]]:
    """family → (category, {weight: path}) for the system fonts on this machine."""
    found = {}
    dirs = [d for d in _system_dirs() if d.is_dir()]
    for family, (category, weights) in SYSTEM_FONTS.items():
        paths = {}
        for w, names in weights.items():
            for d in dirs:
                p = next((d / n for n in names if (d / n).is_file()), None)
                if p:
                    paths[w] = p
                    break
        if paths:
            found[family] = (category, paths)
    return found


def font_files(family: str) -> dict[int, Path]:
    """weight → file for a family: the Google Fonts cache, Fontshare files, or the system fonts."""
    if family in SYSTEM_FONTS:
        return system_fonts().get(family, ("", {}))[1]
    d = font_dir()
    stem = family.replace(" ", "_")
    out = {}
    if family in FONTSHARE:
        for w in FONTSHARE_WEIGHTS:
            p = next((q for q in (d / "fontshare" / f"{stem}-{w}.otf", d / "fontshare" / f"{stem}-{w}.ttf") if q.is_file()), None)
            if p:
                out[w] = p
        return out
    for w in WEIGHTS:
        p = d / f"{stem}-{w}.ttf"
        if p.is_file() and p.stat().st_size:
            out[w] = p
    return out


def available() -> bool:
    return font_dir().is_dir() or bool(system_fonts())


@functools.lru_cache(maxsize=256)
def _font(path: str) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, RENDER_SIZE)


# --- strips ------------------------------------------------------------------------------------

def _strip(cov: np.ndarray) -> np.ndarray | None:
    """Ink coverage (0–1) trimmed to the ink and scaled to STRIP_HEIGHT px high."""
    mask = cov >= 0.3
    rows, cols = np.flatnonzero(mask.any(1)), np.flatnonzero(mask.any(0))
    if len(rows) < 2 or len(cols) < 2:
        return None
    cov = cov[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1].astype(np.float32)
    h, w = cov.shape
    width = max(4, round(w * STRIP_HEIGHT / h))
    img = Image.fromarray(cov, mode="F").resize((width, STRIP_HEIGHT), Image.BILINEAR)
    return np.asarray(img, dtype=np.float32)


def crop_strip(rgb: np.ndarray) -> np.ndarray | None:
    from .fonts import ink_coverage

    if rgb.shape[0] < MIN_INK_HEIGHT or rgb.shape[1] < 8:
        return None
    return _strip(ink_coverage(rgb))


@functools.lru_cache(maxsize=4096)
def _render_strip(path: str, text: str) -> np.ndarray | None:
    font = _font(path)
    try:
        left, top, right, bottom = font.getbbox(text)
    except Exception:  # noqa: BLE001 - a font without these glyphs
        return None
    if right - left < 4 or bottom - top < 4:
        return None
    pad = 4
    img = Image.new("L", (right - left + 2 * pad, bottom - top + 2 * pad), 255)
    ImageDraw.Draw(img).text((pad - left, pad - top), text, font=font, fill=0)
    return _strip(1.0 - np.asarray(img, dtype=np.float32) / 255.0)


_KERNEL = np.exp(-np.array([1, 0, 1]) / (2 * 0.8 ** 2))
_KERNEL = (_KERNEL / _KERNEL.sum()).astype(np.float32)


def _blur(a: np.ndarray) -> np.ndarray:
    """A small separable Gaussian (σ 0.8 px): tolerates one-pixel offsets between the two strips."""
    p = np.pad(a, 1, mode="edge")
    rows = p[:, :-2] * _KERNEL[0] + p[:, 1:-1] * _KERNEL[1] + p[:, 2:] * _KERNEL[2]
    return rows[:-2] * _KERNEL[0] + rows[1:-1] * _KERNEL[1] + rows[2:] * _KERNEL[2]


def similarity(target: np.ndarray, candidate: np.ndarray) -> float:
    """0–1: shape correlation after stretching to the same width, times the stretch penalty."""
    ratio = candidate.shape[1] / target.shape[1]
    width_fit = math.exp(-0.5 * (math.log(ratio) / WIDTH_SIGMA) ** 2)
    if width_fit < 1e-3:
        return 0.0
    stretched = np.asarray(Image.fromarray(candidate, mode="F").resize(target.shape[::-1], Image.BILINEAR),
                           dtype=np.float32)
    a, b = _blur(target).ravel(), _blur(stretched).ravel()
    a, b = a - a.mean(), b - b.mean()
    denom = float(np.sqrt((a * a).sum() * (b * b).sum()))
    ncc = float((a * b).sum() / denom) if denom else 0.0
    return max(0.0, ncc) * (0.35 + 0.65 * width_fit)


def _weights_near(available_weights: list[int], weight: int | None) -> list[int]:
    if weight is None:
        return available_weights
    return sorted(available_weights, key=lambda w: abs(w - weight))[:2]


def score_line(strip: np.ndarray, text: str, families: list[str], weight: int | None = None) -> dict[str, tuple[float, int]]:
    """family → (best similarity, weight it was found at), for the families that have files."""
    text = text.strip()
    out: dict[str, tuple[float, int]] = {}
    if not MIN_TEXT <= len(text) <= MAX_TEXT:
        return out
    for family in families:
        files = font_files(family)
        best = (0.0, 0)
        for w in _weights_near(sorted(files), weight):
            cand = _render_strip(str(files[w]), text)
            if cand is None:
                continue
            s = similarity(strip, cand)
            if s > best[0]:
                best = (s, w)
        if best[1]:
            out[family] = best
    return out


def rerank(stage_a: list[tuple[str, float]], lines: list[tuple[np.ndarray, str, float]], weight: int | None = None,
           extra: list[str] | None = None, top: int = 3) -> list[tuple[str, float]] | None:
    """Stage A's ranked (family, score) re-ranked with Stage B, or None when B can't run.

    lines: (crop as H×W×3 uint8, text read, quality 0–1) set in what we take to be one font.
    extra: more families to try (default: every reference family plus the system fonts on this
    machine; Stage A's shortlist alone misses the true family too often).
    Score = A_WEIGHT × Stage A (relative to its best) + (1 − A_WEIGHT) × Stage B (mean similarity
    over the lines, weighted by quality). Families Stage B can't render keep their Stage A part only."""
    if not lines:
        return None
    a = dict(stage_a)
    a_best = max(a.values(), default=0.0) or 1.0
    families = list(dict.fromkeys([f for f, _ in stage_a] + (all_families() if extra is None else extra)))
    totals: dict[str, float] = {}
    q_sum = 0.0
    for rgb, text, quality in lines:
        strip = crop_strip(rgb)
        if strip is None or len(text.strip()) < 3:
            continue
        scores = score_line(strip, text, families, weight)
        if not scores:
            continue
        q_sum += quality
        for fam, (s, _) in scores.items():
            totals[fam] = totals.get(fam, 0.0) + s * quality
    if q_sum == 0:
        return None
    combined = {f: A_WEIGHT * a.get(f, 0.0) / a_best + (1 - A_WEIGHT) * totals.get(f, 0.0) / q_sum for f in families}
    ranked = sorted(combined.items(), key=lambda kv: -kv[1])
    return [(f, round(s, 2)) for f, s in ranked[:top]]


def all_families() -> list[str]:
    from . import font_refs

    return [f[0] for f in font_refs.FAMILIES] + list(system_fonts()) + fontshare_families()


@functools.lru_cache(maxsize=1)
def fontshare_families() -> list[str]:
    return [f for f in FONTSHARE if font_files(f)]


def category_of(family: str) -> str | None:
    """Category of a system or Fontshare font Stage B may add (Google families' come from font_refs)."""
    return SYSTEM_FONTS.get(family, (None,))[0] or FONTSHARE.get(family)
