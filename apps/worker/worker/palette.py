"""Exact colours from pixels, so hex values don't depend on the LLM's guesses.

`extract_palette` gives the dominant colours (the analysis job's palette); `measure_colors_image`
gives the same palette plus roles (canvas, surface, ink, accent) and WCAG contrast, for plain
images with no DOM to read (Measure tools, input B).

How: a 256 px sample (nearest-neighbour, so no new blended colours appear), anti-aliased edge
pixels dropped (a pixel lying between a darker and a lighter neighbour, like the grey rim of
black text on white), k-means in CIELAB so "close" means close to the eye, and each colour
reported as the most common real pixel of its cluster: flat UI colours come back exact,
not as a cluster average.
"""

from __future__ import annotations

from typing import Iterable

import numpy as np
from PIL import Image
from pydantic import BaseModel, Field
from sklearn.cluster import KMeans

SAMPLE_SIZE = 256  # longest side of the clustering sample
INK_SAMPLE_SIZE = 768  # text is thin: ink is looked for in a finer sample
MAX_FIT_PIXELS = 20_000  # k-means fits on at most this many pixels, then labels all of them
K_MAX = 12
MIN_SHARE = 0.02  # extract_palette: ignore colours covering less than 2% of the image
MIN_ROLE_SHARE = 0.003  # roles may use smaller colours (text, an accent button)
MERGE_DE = 3.5  # ΔE (CIE76) under which two cluster centres count as one colour (subtle panels are ~3–6 apart)
BLEND_MIN_DE = 25.0  # neighbours must differ this much for a pixel between them to be an edge blend
SURFACE_MIN_SHARE = 0.05
ACCENT_MIN_CHROMA = 30.0  # Lab C*: below this a colour reads as neutral
ACCENT_MAX_SHARE = 0.35


# --- colour maths ---------------------------------------------------------------------------

def srgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    """(..., 3) sRGB 0–255 → CIELAB (D65)."""
    c = np.asarray(rgb, dtype=np.float64) / 255.0
    lin = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    m = np.array([[0.4124564, 0.3575761, 0.1804375],
                  [0.2126729, 0.7151522, 0.0721750],
                  [0.0193339, 0.1191920, 0.9503041]])
    xyz = lin @ m.T / np.array([0.95047, 1.0, 1.08883])
    f = np.where(xyz > (6 / 29) ** 3, np.cbrt(xyz), xyz / (3 * (6 / 29) ** 2) + 4 / 29)
    return np.stack([116 * f[..., 1] - 16, 500 * (f[..., 0] - f[..., 1]), 200 * (f[..., 1] - f[..., 2])], axis=-1)


def relative_luminance(rgb: Iterable[float]) -> float:
    c = np.asarray(list(rgb), dtype=np.float64) / 255.0
    lin = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return float(0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2])


def contrast_ratio(a: str | Iterable[float], b: str | Iterable[float]) -> float:
    """WCAG 2 contrast ratio, 1–21."""
    la, lb = (relative_luminance(hex_to_rgb(x) if isinstance(x, str) else x) for x in (a, b))
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def hex_to_rgb(hex_: str) -> tuple[int, int, int]:
    h = hex_.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def to_hex(rgb: np.ndarray) -> str:
    r, g, b = (int(round(float(v))) for v in np.clip(rgb, 0, 255))
    return f"#{r:02x}{g:02x}{b:02x}"


def chroma(lab: np.ndarray) -> np.ndarray:
    return np.hypot(lab[..., 1], lab[..., 2])


# --- sampling ------------------------------------------------------------------------------

def to_rgb(image: Image.Image) -> Image.Image:
    """RGB, with any transparency composited onto white (how it shows on a page)."""
    if image.mode in ("RGBA", "LA", "P") and (image.mode != "P" or "transparency" in image.info):
        rgba = image.convert("RGBA")
        out = Image.new("RGB", rgba.size, (255, 255, 255))
        out.paste(rgba, mask=rgba.getchannel("A"))
        return out
    return image.convert("RGB")


def sample(image: Image.Image, size: int = SAMPLE_SIZE) -> np.ndarray:
    """H×W×3 uint8, longest side at most `size`, nearest-neighbour (only real pixel values)."""
    rgb = to_rgb(image)
    scale = size / max(rgb.size)
    if scale < 1:
        rgb = rgb.resize((max(1, round(rgb.width * scale)), max(1, round(rgb.height * scale))), Image.NEAREST)
    return np.asarray(rgb, dtype=np.uint8)


def blend_mask(rgb: np.ndarray, lab: np.ndarray | None = None) -> np.ndarray:
    """True where a pixel is an anti-aliased mix of two neighbouring colours (text and shape edges):
    its 8 neighbours include a clearly darker and a clearly lighter colour and it lies on the line
    between them, not at either end."""
    lab = srgb_to_lab(rgb) if lab is None else lab
    h, w = lab.shape[:2]
    if h < 3 or w < 3:
        return np.zeros((h, w), dtype=bool)
    pad = np.pad(lab, ((1, 1), (1, 1), (0, 0)), mode="edge")
    shifts = [pad[1 + dy:1 + dy + h, 1 + dx:1 + dx + w] for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx]
    stack = np.stack(shifts)  # 8×H×W×3
    light = stack[..., 0]
    rows, cols = np.indices((h, w))
    a = stack[light.argmin(0), rows, cols]  # darkest neighbour
    b = stack[light.argmax(0), rows, cols]  # lightest neighbour
    ab = b - a
    span2 = (ab ** 2).sum(-1)
    t = ((lab - a) * ab).sum(-1) / np.maximum(span2, 1e-9)
    residual = np.linalg.norm(lab - (a + t[..., None] * ab), axis=-1)
    span = np.sqrt(span2)
    return (span > BLEND_MIN_DE) & (t > 0.12) & (t < 0.88) & (residual < np.maximum(6.0, 0.25 * span))


# --- clustering ----------------------------------------------------------------------------

class Swatch(BaseModel):
    hex: str
    share: float = Field(description="Share of the image's (non-edge) pixels, 0–1")


def _cluster(pixels: np.ndarray, lab: np.ndarray, k: int) -> list[tuple[str, float, np.ndarray]]:
    """[(hex, share, lab centre)] largest first; centres closer than MERGE_DE merged."""
    if len(pixels) == 0:
        return []
    codes = (pixels[:, 0].astype(np.int64) << 16) | (pixels[:, 1].astype(np.int64) << 8) | pixels[:, 2]
    distinct = len(np.unique(codes))
    n_clusters = max(1, min(k, distinct))
    rng = np.random.default_rng(0)
    fit = lab if len(lab) <= MAX_FIT_PIXELS else lab[rng.choice(len(lab), MAX_FIT_PIXELS, replace=False)]
    model = KMeans(n_clusters=n_clusters, n_init=4, random_state=0).fit(fit)
    labels = model.predict(lab) if len(fit) != len(lab) else model.labels_
    centres = model.cluster_centers_

    # Merge near-identical centres: each smaller one joins the largest kept centre near it.
    counts = np.bincount(labels, minlength=n_clusters)
    target = np.arange(n_clusters)
    kept: list[int] = []
    for i in np.argsort(-counts, kind="stable"):
        near = next((j for j in kept if np.linalg.norm(centres[i] - centres[j]) < MERGE_DE), None)
        if near is None:
            kept.append(int(i))
        else:
            target[i] = near
    labels = target[labels]

    out = []
    total = len(labels)
    for idx in np.unique(labels):
        member = labels == idx
        values, freq = np.unique(codes[member], return_counts=True)
        mode = int(values[freq.argmax()])
        rgb = np.array([(mode >> 16) & 255, (mode >> 8) & 255, mode & 255])
        out.append((to_hex(rgb), member.sum() / total, lab[member].mean(0)))
    out.sort(key=lambda s: -s[1])
    return out


def _clusters_of(image: Image.Image, k: int = K_MAX) -> list[tuple[str, float, np.ndarray]]:
    rgb = sample(image)
    lab = srgb_to_lab(rgb)
    keep = ~blend_mask(rgb, lab)
    if keep.sum() < 0.2 * keep.size:  # almost all edges (tiny or noisy image): keep everything
        keep[:] = True
    return _cluster(rgb[keep], lab[keep], k)


def extract_palette(image: Image.Image, k: int = 8) -> list[str]:
    """Up to `k` dominant colours as hex strings, most common first."""
    return [hex_ for hex_, share, _ in _clusters_of(image, max(k, 1)) if share >= MIN_SHARE][:k]


# --- roles ---------------------------------------------------------------------------------

class Contrast(BaseModel):
    pair: str = Field(description="e.g. ink/canvas")
    ratio: float
    aa: bool = Field(description="≥ 4.5: passes WCAG AA for body text")
    aa_large: bool = Field(description="≥ 3: passes AA for large text and UI parts")


class ImageColors(BaseModel):
    """Colours measured from pixels. Roles are heuristics on area and contrast, not a reading of CSS."""
    source: str = "pixels"
    colors: dict[str, str] = Field(description="role → hex: canvas, surface, ink, accent (only the ones found)")
    palette: list[Swatch]
    contrast: list[Contrast]
    confidence: float = Field(description="0–1: how much the roles can be trusted")


def measure_colors_image(image: Image.Image, text_boxes: list[tuple[int, int, int, int]] | None = None,
                         k: int = K_MAX) -> ImageColors:
    """Palette + roles for an image with no DOM. `text_boxes` (x0, y0, x1, y1 in the image's own
    pixels, e.g. from OCR) make the ink role far more reliable. `k`: most clusters (palette size)."""
    clusters = _clusters_of(image, k)
    roles: dict[str, str] = {}
    conf = 0.0
    if not clusters:
        return ImageColors(colors={}, palette=[], contrast=[], confidence=0.0)

    canvas_hex, canvas_share, canvas_lab = clusters[0]
    roles["canvas"] = canvas_hex
    conf += 0.4 * min(1.0, canvas_share / 0.4)  # a canvas covering < 40% is a weak "canvas"

    # Surface: a sizeable neutral area close to (but not) the canvas: cards, panels, sidebars.
    for hex_, share, lab in clusters[1:]:
        de = float(np.linalg.norm(lab - canvas_lab))
        if share >= SURFACE_MIN_SHARE and 2.0 <= de <= 30.0 and chroma(lab) < 20:
            roles["surface"] = hex_
            break

    ink, ink_conf = _ink_from_boxes(image, text_boxes, canvas_lab) if text_boxes else (None, 0.0)
    if ink is None:
        ink, ink_conf = _ink_from_pixels(image, canvas_lab, canvas_hex)
    if ink:
        roles["ink"] = ink
        conf += 0.4 * ink_conf

    # Accent: the most saturated colour that covers a small area (a button, a link, a highlight).
    best, best_score = None, 0.0
    for hex_, share, lab in clusters[1:]:
        c = float(chroma(lab))
        if c < ACCENT_MIN_CHROMA or not (MIN_ROLE_SHARE <= share <= ACCENT_MAX_SHARE) or hex_ == ink:
            continue
        score = c * np.sqrt(share)
        if score > best_score:
            best, best_score = hex_, score
    if best:
        roles["accent"] = best
        conf += 0.2

    contrast = [_contrast(f"{a}/{b}", roles[a], roles[b])
                for a, b in (("ink", "canvas"), ("ink", "surface"), ("accent", "canvas")) if a in roles and b in roles]
    palette = [Swatch(hex=h, share=round(float(s), 4)) for h, s, _ in clusters if s >= MIN_ROLE_SHARE]
    return ImageColors(colors=roles, palette=palette, contrast=contrast, confidence=round(min(conf, 1.0), 2))


def _contrast(pair: str, a: str, b: str) -> Contrast:
    ratio = contrast_ratio(a, b)
    return Contrast(pair=pair, ratio=round(ratio, 2), aa=ratio >= 4.5, aa_large=ratio >= 3.0)


def _foreground(rgb: np.ndarray, bg_lab: np.ndarray, min_de: float = 25.0) -> list[tuple[str, float, np.ndarray]]:
    """Clusters of the solid (non-edge) pixels that stand out from `bg_lab`."""
    lab = srgb_to_lab(rgb)
    keep = ~blend_mask(rgb, lab) & (np.linalg.norm(lab - bg_lab, axis=-1) > min_de)
    return _cluster(rgb[keep], lab[keep], 4) if keep.sum() >= 4 else []


def _ink_from_pixels(image: Image.Image, canvas_lab: np.ndarray, canvas_hex: str) -> tuple[str | None, float]:
    """Highest-contrast neutral-ish colour among what stands out from the canvas, in a finer sample."""
    rgb = sample(image, INK_SAMPLE_SIZE)
    fg = _foreground(rgb, canvas_lab)
    fg_share = sum(s for _, s, _ in fg) if fg else 0.0
    best, best_ratio = None, 0.0
    for hex_, share, lab in fg:
        if share < 0.1 or chroma(lab) > 40:
            continue
        ratio = contrast_ratio(hex_, canvas_hex)
        if ratio > best_ratio:
            best, best_ratio = hex_, ratio
    if best is None:
        return None, 0.0
    # Without text boxes this is a guess: solid foreground could be shapes, photos, icons.
    return best, 0.5 if fg_share else 0.3


def _ink_from_boxes(image: Image.Image, boxes: list[tuple[int, int, int, int]], canvas_lab: np.ndarray) -> tuple[str | None, float]:
    """Per text box: background = its most common colour, text = the highest-contrast colour inside.
    Ink = the text colour used most (by box area) on boxes that sit on the canvas."""
    rgb_img = to_rgb(image)
    votes: dict[str, float] = {}
    for x0, y0, x1, y1 in boxes:
        crop = rgb_img.crop((max(0, x0), max(0, y0), min(rgb_img.width, x1), min(rgb_img.height, y1)))
        if crop.width < 4 or crop.height < 4:
            continue
        px = np.asarray(crop, dtype=np.uint8)
        clusters = _cluster(px.reshape(-1, 3), srgb_to_lab(px).reshape(-1, 3), 3)
        if not clusters:
            continue
        bg_hex, _, bg_lab = clusters[0]
        on_canvas = np.linalg.norm(bg_lab - canvas_lab) < 12
        fg = [c for c in _foreground(px, bg_lab) if c[1] >= 0.1]
        if not fg:
            continue
        hex_ = max(fg, key=lambda c: contrast_ratio(c[0], bg_hex))[0]
        votes[hex_] = votes.get(hex_, 0.0) + crop.width * crop.height * (1.0 if on_canvas else 0.15)
    if not votes:
        return None, 0.0
    ink = max(votes, key=votes.get)
    return ink, 0.5 + 0.5 * votes[ink] / sum(votes.values())

