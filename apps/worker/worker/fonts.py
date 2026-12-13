"""Fonts from pixels (Measure tools, input B: a plain image with no DOM to read).

A picture can't tell us the font's name, so this never claims one. It reads the text lines (OCR),
measures each line's letterforms and returns, per role (display, heading, body, mono):
a category (serif, geometric sans, grotesk, mono, display), the 3 nearest Google Fonts labelled
"similar to", an estimated size and weight, and a confidence.

Letterform measurements, all relative to the x-height so size doesn't matter:
  stem      vertical stroke width (from horizontal ink runs in the x-height band) → weight
  hair      horizontal stroke width (short vertical runs)
  contrast  stem / hair → high for Didone-like serifs, ~1 for monolines and mono
  density   ink share of the x-height band
  width     ink width per character
  ascender  ascender height / x-height (only when the text has ascenders)
  serif     ink run width at the feet and at the x-line vs mid-letter → serifs widen them
  mono      how well glyph centres sit on one fixed pitch (0 = perfect grid)
  holes     counters (the enclosed white of o, e, a, d…): width/height, area / x-height², and how
            much of their box they fill → round geometric counters vs squarer grotesk ones
Each is compared against the same measurements of Google Fonts rendered at several sizes and
weights (font_refs.py, built by tools/build_font_refs.py), nearest neighbours win.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
from dataclasses import dataclass

import numpy as np
from PIL import Image
from pydantic import BaseModel, Field

from .palette import srgb_to_lab, to_rgb

log = logging.getLogger("worker.fonts")

FEATURES = ("stem", "hair", "contrast", "density", "width", "ascender", "serif_foot", "serif_top", "mono",
            "hole_aspect", "hole_area", "hole_fill")
# How much each measurement counts in the distance (after scaling by its spread across the references).
WEIGHTS = np.array([1.5, 1.0, 1.25, 0.75, 1.0, 0.75, 1.25, 1.0, 2.0, 1.25, 1.0, 1.0])
MIN_X_HEIGHT = 5  # px: smaller text has too few pixels to say anything
MIN_CHARS = 4
MAX_LINES = 60  # most text lines measured per image (largest first)
OCR_MAX_SIDE = 2000  # the image is shrunk to this for OCR (boxes scaled back to full size)
ASCENDERS = set("bdfhklt")
MONO_MIN_CHARS = 10
MONO_MAX_ERROR = 0.065  # code lines measure ≤ 0.06; proportional text ~0.2
NARROW = set("iljtfrI1.,:;!'")
CATEGORIES = ("serif", "geometric sans", "grotesk", "mono", "display")


# --- measuring one line ----------------------------------------------------------------------

@dataclass
class LineFeatures:
    values: np.ndarray  # FEATURES order; nan = not measurable for this text
    x_height: float  # px
    case: str  # "lower" (mostly lowercase) or "upper" (caps: the band measured is the cap height)
    quality: float  # 0–1: how clean the measurement looked


def ink_coverage(rgb: np.ndarray) -> np.ndarray:
    """How much of each pixel of a line crop is text, 0–1. Background = the crop's border colour,
    text colour = the most distinct solid pixels (Otsu in Lab), coverage = where a pixel sits between
    the two in RGB, which is how anti-aliasing blends them. Works for light-on-dark too, and keeps the
    sub-pixel stroke widths that a plain threshold rounds away at small sizes."""
    lab = srgb_to_lab(rgb)
    rgbf = rgb.astype(float)
    edge = lambda a: np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])  # noqa: E731
    bg_lab, bg = np.median(edge(lab), axis=0), np.median(edge(rgbf), axis=0)
    dist = np.linalg.norm(lab - bg_lab, axis=-1)
    solid = dist > max(_otsu(dist), 15.0)
    if not solid.any():
        return np.zeros(dist.shape)
    ink = np.median(rgbf[solid & (dist >= np.percentile(dist[solid], 75))], axis=0)
    v = ink - bg
    if (v ** 2).sum() < 1:
        return solid.astype(float)
    return np.clip((rgbf - bg) @ v / (v ** 2).sum(), 0.0, 1.0)


def _otsu(values: np.ndarray) -> float:
    hist, edges = np.histogram(values, bins=64)
    if hist.sum() == 0:
        return 0.0
    p = hist / hist.sum()
    centres = (edges[:-1] + edges[1:]) / 2
    w0 = np.cumsum(p)
    m0 = np.cumsum(p * centres)
    mt = m0[-1]
    w1 = 1 - w0
    with np.errstate(divide="ignore", invalid="ignore"):
        between = (mt * w0 - m0) ** 2 / (w0 * w1)
    between[~np.isfinite(between)] = 0
    return float(centres[int(between.argmax())])


def _runs(mask_1d: np.ndarray) -> np.ndarray:
    """Lengths of the runs of True."""
    padded = np.concatenate([[False], mask_1d, [False]]).astype(np.int8)
    d = np.diff(padded)
    return np.flatnonzero(d == -1) - np.flatnonzero(d == 1)


def _soft_runs(cov_1d: np.ndarray, threshold: float = 0.15) -> np.ndarray:
    """Widths of the strokes along a row or column: each run of coverage > threshold, summed."""
    padded = np.concatenate([[False], cov_1d > threshold, [False]]).astype(np.int8)
    d = np.diff(padded)
    starts, ends = np.flatnonzero(d == 1), np.flatnonzero(d == -1)
    total = np.concatenate([[0.0], np.cumsum(cov_1d)])
    return total[ends] - total[starts]


def _band_runs(cov: np.ndarray, rows: range) -> np.ndarray:
    out = [_soft_runs(cov[r]) for r in rows if 0 <= r < cov.shape[0]]
    return np.concatenate(out) if out else np.array([])


def text_case(text: str) -> str:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return "lower"
    return "upper" if sum(c.isupper() for c in letters) / len(letters) > 0.7 else "lower"


def line_features(rgb: np.ndarray, text: str) -> LineFeatures | None:
    """Measurements of one line of text (crop as H×W×3 uint8, the text it reads)."""
    text = text.strip()
    chars = len(text)
    if chars < MIN_CHARS or rgb.shape[0] < 6 or rgb.shape[1] < 6:
        return None
    cov = ink_coverage(rgb)
    mask = cov >= 0.5
    rows = np.flatnonzero(mask.any(1))
    cols = np.flatnonzero(mask.any(0))
    if len(rows) < MIN_X_HEIGHT or len(cols) < 6:
        return None
    r0, r1 = max(0, rows[0] - 1), min(mask.shape[0], rows[-1] + 2)  # keep one anti-aliased row/column around
    c0, c1 = max(0, cols[0] - 1), min(mask.shape[1], cols[-1] + 2)
    cov, mask = cov[r0:r1, c0:c1], mask[r0:r1, c0:c1]
    first_ink = rows[0] - r0
    h_total = mask.shape[0]
    w_total = cols[-1] - cols[0] + 1

    # x-height (cap height for caps): the dense band of rows around the densest row.
    profile = mask.sum(1).astype(float)
    dense = profile >= 0.45 * np.percentile(profile, 95)
    peak = int(profile.argmax())
    top = peak
    while top > 0 and dense[top - 1]:
        top -= 1
    base = peak
    while base < h_total - 1 and dense[base + 1]:
        base += 1
    if base - top + 1 < MIN_X_HEIGHT:
        return None
    # Sub-pixel x-height: the band's inner rows count whole, its edge rows and the anti-aliased rows
    # just outside count by how covered they are.
    soft = cov.sum(1)
    full = np.median(soft[top + 1:base]) if base - top > 2 else soft[top:base + 1].max()
    edge = [r for r in (top - 1, top, base, base + 1) if 0 <= r < h_total]
    xh = (base - top - 1) + float(np.clip(soft[edge] / max(full, 1e-9), 0, 1).sum())
    case = text_case(text)

    mid = range(top + round(0.3 * xh), top + round(0.7 * xh) + 1)
    h_runs = _band_runs(cov, mid)
    stem = float(np.median(h_runs)) if len(h_runs) else math.nan

    band = cov[max(0, top - 1):base + 2]
    v_runs = np.concatenate([_soft_runs(band[:, c]) for c in range(band.shape[1])]) if band.size else np.array([])
    v_short = v_runs[v_runs < 0.6 * xh]
    hair = float(np.median(v_short)) if len(v_short) else math.nan

    foot_rows = range(base - max(1, round(0.12 * xh)) + 1, base + 1)
    top_rows = range(top, top + max(1, round(0.12 * xh)))
    foot = _band_runs(cov, foot_rows)
    topr = _band_runs(cov, top_rows)
    serif_foot = float(np.median(foot)) / stem if len(foot) and stem else math.nan
    serif_top = float(np.median(topr)) / stem if len(topr) and stem else math.nan

    has_asc = case == "lower" and any(c in ASCENDERS for c in text)
    ascender = (base + 1 - first_ink) / xh if has_asc else math.nan

    width = w_total / xh / chars
    density = float(cov[top:base + 1].mean())
    # Fixed pitch only shows when the text has narrow glyphs (i, l, t…); all-caps words mostly don't.
    telling = any(c in NARROW for c in text)
    mono = _mono_error(mask, text) if chars >= 6 and telling else math.nan

    values = np.array([stem / xh, hair / xh, stem / hair if hair else math.nan, density, width,
                       ascender, serif_foot, serif_top, mono, *_holes(mask, xh)], dtype=float)
    quality = min(1.0, xh / 12) * min(1.0, chars / 12)
    return LineFeatures(values=values, x_height=float(xh), case=case, quality=quality)


def _holes(mask: np.ndarray, xh: float) -> tuple[float, float, float]:
    """Median counter shape: (width / height, area / x-height², area / box area)."""
    import cv2

    inv = np.pad(~mask, 1, constant_values=True).astype(np.uint8)
    n, _, stats, _ = cv2.connectedComponentsWithStats(inv, connectivity=4)
    holes = [s for s in stats[2:] if s[4] >= 3] if n > 2 else []  # label 1 = the outside (touches the pad)
    holes = [s for s in holes if s[0] > 0 and s[1] > 0]
    if not holes:
        return math.nan, math.nan, math.nan
    h = np.array(holes, dtype=float)
    w_, h_, a_ = h[:, 2], h[:, 3], h[:, 4]
    return float(np.median(w_ / h_)), float(np.median(a_)) / xh ** 2, float(np.median(a_ / (w_ * h_)))


def _mono_error(mask: np.ndarray, text: str) -> float:
    """Mean distance (in pitches, 0–0.5) of glyph centres from a fixed-pitch grid spanning the line.
    Fixed-width fonts sit on it (~0.05); proportional ones scatter (~0.2–0.25)."""
    import cv2

    n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    spans = sorted((int(s[0]), int(s[0] + s[2])) for s in stats[1:] if s[4] >= 2)
    merged: list[list[int]] = []
    for x0, x1 in spans:  # i/j dots, accents, broken strokes: overlapping in x = same glyph
        if merged and x0 < merged[-1][1] - 0.3 * (x1 - x0):
            merged[-1][1] = max(merged[-1][1], x1)
        else:
            merged.append([x0, x1])
    slots = len(text)
    if len(merged) < 4 or slots < 2:
        return math.nan
    centres = np.array([(a + b) / 2 for a, b in merged])
    pitch = (centres[-1] - centres[0]) / (slots - 1)
    if pitch <= 0:
        return math.nan
    pos = (centres - centres[0]) / pitch
    return float(np.mean(np.abs(pos - np.round(pos))))


# --- matching against Google Fonts -----------------------------------------------------------

class SimilarFont(BaseModel):
    family: str
    score: float = Field(description="0–1 likeness to what was measured")


class FontGuess(BaseModel):
    """What a role's text looks like. `similar_to` are look-alikes, not the font used."""
    category: str = Field(description="serif | geometric sans | grotesk | mono | display")
    category_confidence: float
    similar_to: list[SimilarFont] = Field(description="3 nearest Google Fonts, labelled 'similar to'")
    size: int = Field(description="Estimated font size in the image's pixels (CSS px × device pixel ratio)")
    weight: int = Field(description="Estimated weight, 100–900")
    confidence: float
    sample: str = Field(description="Some of the text read for this role")


class ImageFonts(BaseModel):
    source: str = "pixels"
    fonts: dict[str, FontGuess] = Field(description="role → guess: display, heading, body, mono (only those found)")
    lines: int = Field(description="Text lines measured")
    confidence: float


@dataclass
class _Refs:
    families: list[str]
    categories: list[str]
    x_height_em: np.ndarray  # per family
    fam: np.ndarray  # per entry: family index
    weight: np.ndarray
    case: np.ndarray  # 0 lower, 1 upper
    x_height: np.ndarray  # px at which the entry was rendered
    values: np.ndarray  # entries × FEATURES
    scale: np.ndarray  # spread of each feature across entries
    classifier: object = None  # category model, trained on first use


def _row(values: np.ndarray, x_height: np.ndarray | float, case: np.ndarray | int) -> np.ndarray:
    """Classifier input: the measurements plus size (log x-height) and case."""
    return np.column_stack([np.atleast_2d(values), np.log(np.atleast_1d(x_height)), np.atleast_1d(case)])


def _category_model(refs: _Refs):
    """A random forest over the reference entries: it beats nearest-neighbour voting on families it
    has never seen (75% vs 64% in tools/build_font_refs.py's check), mostly on geometric vs grotesk.
    Trained here (~1 s, deterministic) rather than shipped as a pickle."""
    if refs.classifier is None:
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.impute import SimpleImputer
        from sklearn.pipeline import make_pipeline

        X = _row(refs.values, refs.x_height, refs.case)
        y = np.array([refs.categories[f] for f in refs.fam])
        refs.classifier = make_pipeline(
            SimpleImputer(strategy="median"),
            RandomForestClassifier(n_estimators=200, min_samples_leaf=3, class_weight="balanced", random_state=0, n_jobs=1),
        ).fit(X, y)
    return refs.classifier


_refs_cache: _Refs | None = None


def references() -> _Refs:
    global _refs_cache
    if _refs_cache is None:
        from . import font_refs

        fams = font_refs.FAMILIES
        entries = np.array(font_refs.ENTRIES, dtype=float)
        values = entries[:, 4:]
        scale = np.nanstd(values, axis=0)
        scale[~(scale > 0)] = 1.0
        _refs_cache = _Refs(
            families=[f[0] for f in fams], categories=[f[1] for f in fams],
            x_height_em=np.array([f[2] for f in fams]),
            fam=entries[:, 0].astype(int), weight=entries[:, 1].astype(int), case=entries[:, 2].astype(int),
            x_height=entries[:, 3], values=values, scale=scale)
    return _refs_cache


def _distances(f: LineFeatures, refs: _Refs) -> np.ndarray:
    """Distance from a line to each reference entry; entries rendered at a very different size or
    in the other case count as far away. NaN measurements are skipped on either side."""
    diff = (refs.values - f.values) / refs.scale
    ok = ~np.isnan(diff)
    w = np.where(ok, WEIGHTS, 0.0)
    d = np.sqrt(np.nansum(np.where(ok, diff, 0.0) ** 2 * w, axis=1) / np.maximum(w.sum(1), 1e-9))
    size_gap = np.abs(np.log(refs.x_height / f.x_height))
    d = d + 0.6 * np.maximum(size_gap - math.log(1.35), 0)
    d[refs.case != (1 if f.case == "upper" else 0)] = np.inf
    return d


def match_line(f: LineFeatures, refs: _Refs | None = None) -> dict:
    """Per family: best distance (and that entry's weight)."""
    refs = refs or references()
    d = _distances(f, refs)
    best: dict[int, tuple[float, int]] = {}
    for i in np.argsort(d):
        if not np.isfinite(d[i]):
            break
        fam = int(refs.fam[i])
        if fam not in best:
            best[fam] = (float(d[i]), int(refs.weight[i]))
    return best


def _score(distance: float) -> float:
    return math.exp(-distance ** 2)


def guess(lines: list[tuple[LineFeatures, str]], refs: _Refs | None = None, candidates: int = 3) -> FontGuess | None:
    """One guess for several lines set in (we assume) the same font: scores summed per family,
    each line weighted by how clean it measured."""
    refs = refs or references()
    fam_score: dict[int, float] = {}
    weight_votes: dict[int, float] = {}
    total_q = 0.0
    for f, _ in lines:
        best = match_line(f, refs)
        if not best:
            continue
        total_q += f.quality
        ranked = sorted(best.items(), key=lambda kv: kv[1][0])
        for fam, (dist, weight) in ranked[:12]:
            s = _score(dist) * f.quality
            fam_score[fam] = fam_score.get(fam, 0.0) + s
        top_w = ranked[0][1][1]  # weight of the closest entry
        weight_votes[top_w] = weight_votes.get(top_w, 0.0) + f.quality
    if not fam_score or total_q == 0:
        return None
    ranked = sorted(fam_score.items(), key=lambda kv: -kv[1])
    model = _category_model(refs)
    q = np.array([f.quality for f, _ in lines])
    rows = np.vstack([_row(f.values, f.x_height, int(f.case == "upper")) for f, _ in lines])
    proba = (model.predict_proba(rows) * q[:, None]).sum(0) / q.sum()
    best = int(proba.argmax())
    category, cat_conf = str(model.classes_[best]), float(proba[best])
    x_h = float(np.median([f.x_height for f, _ in lines]))
    case = lines[0][0].case
    # Caps lines measure cap height (≈ 1.4 × x-height for most fonts).
    # x-height in em of the 3 look-alikes, weighted by likeness: one wrong family can't skew the size.
    top3 = ranked[:3]
    top_sum = sum(s for _, s in top3)
    em = (sum(refs.x_height_em[fam] * s for fam, s in top3) / top_sum if top_sum > 0
          else float(np.mean([refs.x_height_em[fam] for fam, _ in top3])))
    size = x_h / (em * (1.4 if case == "upper" else 1.0))
    weight = max(weight_votes, key=weight_votes.get)
    fit = ranked[0][1] / total_q  # mean likeness of the best family, 0–1
    chars = sum(len(t) for _, t in lines)
    confidence = cat_conf * (0.4 + 0.6 * fit) * min(1.0, chars / 30)
    sample = " / ".join(t for _, t in lines)[:60]
    return FontGuess(
        category=category, category_confidence=round(cat_conf, 2),
        similar_to=[SimilarFont(family=refs.families[fam], score=round(s / total_q, 2)) for fam, s in ranked[:candidates]],
        size=int(round(size)), weight=int(weight), confidence=round(confidence, 2), sample=sample)


# --- whole image -----------------------------------------------------------------------------

@dataclass
class TextLine:
    text: str
    box: tuple[int, int, int, int]  # x0, y0, x1, y1 in the image's pixels
    score: float


_ocr = None
_ocr_lock = threading.Lock()


def _engine():
    global _ocr
    with _ocr_lock:
        if _ocr is None:
            from rapidocr import RapidOCR  # models ship inside the wheel; first call loads them (~4 s)

            logging.getLogger("RapidOCR").setLevel(logging.WARNING)
            _ocr = RapidOCR(params={"Global.log_level": "warning"})
        return _ocr


def read_text(image: Image.Image) -> list[TextLine]:
    """Text lines with boxes (OCR). Empty if OCR isn't available or finds nothing."""
    rgb = to_rgb(image)
    scale = min(1.0, OCR_MAX_SIDE / max(rgb.size))
    small = rgb if scale == 1 else rgb.resize((round(rgb.width * scale), round(rgb.height * scale)), Image.LANCZOS)
    try:
        result = _engine()(np.asarray(small))
    except Exception as err:  # noqa: BLE001 - OCR is best effort; colours still work without it
        log.warning("OCR failed: %s", str(err)[:200])
        return []
    if result is None or getattr(result, "boxes", None) is None or result.txts is None:
        return []
    lines = []
    for box, text, score in zip(result.boxes, result.txts, result.scores):
        pts = np.asarray(box, dtype=float) / scale
        x0, y0 = pts.min(0)
        x1, y1 = pts.max(0)
        lines.append(TextLine(text=str(text), box=(int(x0), int(y0), int(math.ceil(x1)), int(math.ceil(y1))), score=float(score)))
    return lines


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class MeasuredLine:
    """One text line as the Font Tool sees it."""
    text: str
    box: tuple[int, int, int, int]
    features: LineFeatures
    crop: np.ndarray  # H×W×3 uint8
    role: str  # display | heading | body | label | mono
    size: float  # x-height in px (cap height / 1.4 for caps), what roles are ranked by


def measure_lines(image: Image.Image, lines: list[TextLine] | None = None,
                  refs: _Refs | None = None) -> list[MeasuredLine]:
    """Every readable text line with its measurements and role. Roles come from size: body = the size
    most of the text is set in, display = the largest text if clearly bigger (≥ 1.8×), heading =
    text between, label = smaller than body (captions, nav); mono = lines that read as fixed-width."""
    rgb = np.asarray(to_rgb(image), dtype=np.uint8)
    lines = read_text(image) if lines is None else lines
    refs = refs or references()
    measured: list[tuple[TextLine, LineFeatures, str, np.ndarray]] = []
    for line in sorted(lines, key=lambda l: -(l.box[3] - l.box[1]))[:MAX_LINES * 2]:
        text = _clean_text(line.text)
        if line.score < 0.6 or len(text) < MIN_CHARS:
            continue
        x0, y0, x1, y1 = line.box
        crop = rgb[max(0, y0):y1, max(0, x0):x1]
        f = line_features(crop, text)
        if f is not None:
            measured.append((line, f, text, crop))
        if len(measured) >= MAX_LINES:
            break
    if not measured:
        return []

    out: list[MeasuredLine] = []
    other = []
    for line, f, text, crop in measured:
        g = guess([(f, text)], refs)
        pitch_err = f.values[FEATURES.index("mono")]
        # Short words ("Sign in", a logo) fall near any grid by chance: mono needs a long line on the grid.
        is_mono = (g and g.category == "mono" and g.category_confidence >= 0.6
                   and len(text) >= MONO_MIN_CHARS and pitch_err < MONO_MAX_ERROR)
        size = f.x_height * (1 / 1.4 if f.case == "upper" else 1)
        if is_mono:
            out.append(MeasuredLine(text, line.box, f, crop, "mono", size))
        else:
            other.append((line, f, text, crop, size))
    if other:
        sizes = np.array([o[4] for o in other])
        weights = np.array([len(o[2]) * o[1].quality for o in other])
        body = _weighted_median(sizes, weights)
        largest = sizes.max()
        for line, f, text, crop, s in other:
            if s <= body * 1.15:
                role = "body" if s >= body * 0.85 else "label"
            elif largest >= body * 1.8 and s >= largest * 0.85:
                role = "display"
            else:
                role = "heading"
            out.append(MeasuredLine(text, line.box, f, crop, role, s))
    return out


# Stage B (font_match.py: render the read text in each candidate and compare) on by default when font
# files are there; FONT_STAGE_B=0 turns it off.
STAGE_B_CANDIDATES = 8
CATEGORY_VOTE = float(os.environ.get("FONT_CATEGORY_VOTE", "0.6"))  # Stage B overrules an unsure classifier above this
STAGE_B_LINES = 4  # lines per role Stage B renders (the cleanest, mid-length ones)


def stage_b_enabled() -> bool:
    from . import font_match

    return os.environ.get("FONT_STAGE_B", "1") != "0" and font_match.available()


def guess_with_crops(items: list[MeasuredLine], refs: _Refs | None = None, stage_b: bool | None = None) -> FontGuess | None:
    """guess() for lines set in one font, re-ranked by Stage B when it can run."""
    refs = refs or references()
    g = guess([(m.features, m.text) for m in items], refs, candidates=STAGE_B_CANDIDATES)
    if g is None:
        return None
    if stage_b if stage_b is not None else stage_b_enabled():
        from . import font_match

        from .font_match import MAX_TEXT, MIN_TEXT

        fit = [m for m in items if MIN_TEXT <= len(m.text) <= MAX_TEXT] or items
        best = sorted(fit, key=lambda m: -m.features.quality * min(len(m.text), 30))[:STAGE_B_LINES]
        ranked = font_match.rerank([(s.family, s.score) for s in g.similar_to],
                                   [(m.crop, m.text, m.features.quality) for m in best], weight=g.weight, top=5)
        if ranked:
            update: dict = {"similar_to": [SimilarFont(family=f, score=s) for f, s in ranked[:3]]}
            category, share = _category_vote(ranked, refs)
            if category and category != g.category and share >= CATEGORY_VOTE and g.category_confidence < 0.6:
                update.update(category=category, category_confidence=round(share * 0.8, 2))
            return g.model_copy(update=update)
    return g.model_copy(update={"similar_to": g.similar_to[:3]})


def _category_vote(ranked: list[tuple[str, float]], refs: _Refs) -> tuple[str | None, float]:
    """The category most of Stage B's best families share, and its share of their score."""
    from .font_match import category_of

    cat_of = dict(zip(refs.families, refs.categories))
    votes: dict[str, float] = {}
    for family, score in ranked[:5]:
        c = cat_of.get(family) or category_of(family)
        if c:
            votes[c] = votes.get(c, 0.0) + score
    if not votes:
        return None, 0.0
    best = max(votes, key=votes.get)
    return best, votes[best] / sum(votes.values())


def measure_fonts_image(image: Image.Image, lines: list[TextLine] | None = None,
                        stage_b: bool | None = None) -> ImageFonts:
    """Fonts per role for an image: display, heading, body, mono (labels are left out here)."""
    refs = references()
    measured = measure_lines(image, lines, refs)
    if not measured:
        return ImageFonts(fonts={}, lines=0, confidence=0.0)
    roles: dict[str, list[MeasuredLine]] = {}
    for m in measured:
        if m.role != "label":
            roles.setdefault(m.role, []).append(m)
    fonts = {role: g for role in ("display", "heading", "body", "mono")
             if role in roles and (g := guess_with_crops(roles[role], refs, stage_b))}
    conf = float(np.mean([g.confidence for g in fonts.values()])) if fonts else 0.0
    return ImageFonts(fonts=fonts, lines=len(measured), confidence=round(conf, 2))


def _weighted_median(values: np.ndarray, weights: np.ndarray) -> float:
    order = np.argsort(values)
    cum = np.cumsum(weights[order])
    return float(values[order][np.searchsorted(cum, cum[-1] / 2)])
