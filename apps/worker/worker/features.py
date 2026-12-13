"""Design features for clustering (COLOR_FONT_TOOLS.md §12.1): what a designer groups by, measured
by code instead of seen by CLIP.

- palette  earth mover's distance between two palettes in CIELAB, weighted by pixel share
- type     same font category (serif, geometric sans, grotesk, mono, display) + shared look-alikes
- layout   ink coverage, whitespace and edge density of the picture, and a dark or light canvas

Per reference, `design_features(measured, palette_hexes, layout)` gathers what its analysis
already holds (observed.measured from measure(), the palette, observed.layout_metrics from
`layout_metrics()`); `palette_similarity` / `type_similarity` / `layout_similarity` give n×n
matrices plus a mask of the pairs where both references have the part. Pure numpy, no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from PIL import Image

from .palette import hex_to_rgb, sample, srgb_to_lab

LAYOUT_SAMPLE = 192  # longest side of the picture the layout metrics are read from
BLOCK = 8  # px: whitespace is counted in blocks this size
INK_DE = 12.0  # ΔE from the canvas above which a pixel counts as ink (text, shapes, images)
FLAT_DE = 6.0  # a block within this ΔE of the canvas everywhere is whitespace
EDGE_DL = 12.0  # L* step between neighbours that counts as an edge
DARK_L = 50.0  # canvas L* below this: a dark design
PALETTE_SIZE = 8  # swatches compared per reference
SINKHORN_EPS = 4.0  # ΔE units: entropic smoothing, small next to the ΔE between distinct colours
SINKHORN_ITERS = 80
PALETTE_SCALE = 25.0  # ΔE at which palette similarity falls to 1/e
CHUNK = 64  # rows of the palette matrix computed at once (memory: CHUNK × n × 8 × 8)
TYPE_CATEGORY_WEIGHT = 0.7  # rest: overlap of the look-alike / rendered families
UNKNOWN_FAMILY = 0.25  # family overlap assumed when one side has no families
DARK_MISMATCH = 0.5  # layout distance added when one canvas is dark and the other light


@dataclass
class DesignFeatures:
    palette: list[tuple[str, float]] = field(default_factory=list)  # (#rrggbb, share), largest first
    category: str | None = None  # the most prominent font's category
    families: set[str] = field(default_factory=set)  # rendered (DOM) or look-alike families, lowercase
    layout: tuple[float, float, float] | None = None  # ink, whitespace, edges (each 0..1)
    dark: bool | None = None


# ---------- per reference ----------

def layout_metrics(image: Image.Image, canvas_hex: str | None = None) -> dict:
    """{"ink", "whitespace", "edges", "dark"} for one picture. The canvas is the measured one when
    given, else the most common colour of the sample."""
    rgb = sample(image, LAYOUT_SAMPLE)
    lab = srgb_to_lab(rgb)
    if canvas_hex:
        canvas = srgb_to_lab(np.array(hex_to_rgb(canvas_hex), dtype=np.float64))
    else:
        flat = rgb.reshape(-1, 3)
        quant = (flat // 8).astype(np.int32)
        keys = quant[:, 0] * 1024 + quant[:, 1] * 32 + quant[:, 2]
        top = np.bincount(keys).argmax()
        canvas = lab.reshape(-1, 3)[keys == top].mean(axis=0)
    de = np.linalg.norm(lab - canvas, axis=-1)
    h, w = de.shape
    hb, wb = h // BLOCK, w // BLOCK
    if hb and wb:
        blocks = de[:hb * BLOCK, :wb * BLOCK].reshape(hb, BLOCK, wb, BLOCK).max(axis=(1, 3))
        whitespace = float((blocks < FLAT_DE).mean())
    else:
        whitespace = float((de < FLAT_DE).mean())
    light = lab[..., 0]
    steps = []
    if w > 1:
        steps.append(np.abs(np.diff(light, axis=1)) > EDGE_DL)
    if h > 1:
        steps.append(np.abs(np.diff(light, axis=0)) > EDGE_DL)
    edges = float(np.mean([s.mean() for s in steps])) if steps else 0.0
    return {"ink": round(float((de > INK_DE).mean()), 4), "whitespace": round(whitespace, 4),
            "edges": round(edges, 4), "dark": bool(canvas[0] < DARK_L)}


def design_features(measured: dict | None, palette_hexes: list[str] | None = None,
                    layout: dict | None = None) -> DesignFeatures:
    """From what an analysis stores: `measured` (Measured as a dict), the code-extracted palette
    (used without shares when nothing was measured) and `layout` (layout_metrics())."""
    from .font_refs import FAMILIES

    out = DesignFeatures()
    m = measured if isinstance(measured, dict) else {}
    swatches = [(s.get("hex"), float(s.get("share") or 0)) for s in (m.get("palette") or [])
                if isinstance(s, dict) and _is_hex(s.get("hex"))]
    if not swatches and palette_hexes:
        hexes = [h for h in palette_hexes if _is_hex(h)][:PALETTE_SIZE]
        swatches = [(h, 1.0) for h in hexes]
    swatches = swatches[:PALETTE_SIZE]
    total = sum(s for _, s in swatches)
    if total > 0:
        out.palette = [(h.lower(), s / total) for h, s in swatches]

    category_of = {name.lower(): cat for name, cat, *_ in FAMILIES}
    fonts = m.get("fonts") if isinstance(m.get("fonts"), dict) else {}
    for role in ("display", "heading", "body", "label", "mono"):
        f = fonts.get(role)
        if not isinstance(f, dict):
            continue
        family = (f.get("family") or "").strip().lower()
        if family:
            out.families.add(family)
        out.families.update(s.strip().lower() for s in (f.get("similar_to") or [])[:3] if isinstance(s, str))
        if out.category is None:
            # DOM fonts carry a name, not a category: the reference table knows it for Google Fonts.
            out.category = f.get("category") or category_of.get(family) or ("mono" if role == "mono" else None)

    lay = layout if isinstance(layout, dict) else {}
    if all(isinstance(lay.get(k), (int, float)) for k in ("ink", "whitespace", "edges")):
        out.layout = (float(lay["ink"]), float(lay["whitespace"]), float(lay["edges"]))
    if isinstance(lay.get("dark"), bool):
        out.dark = lay["dark"]
    elif out.palette:
        out.dark = bool(srgb_to_lab(np.array(hex_to_rgb(out.palette[0][0]), dtype=np.float64))[0] < DARK_L)
    return out


# ---------- pairwise ----------

def palette_similarity(features: list[DesignFeatures]) -> tuple[np.ndarray, np.ndarray]:
    """exp(−EMD / PALETTE_SCALE), EMD in ΔE between share-weighted palettes (Sinkhorn)."""
    n = len(features)
    have = np.array([bool(f.palette) for f in features])
    lab = np.zeros((n, PALETTE_SIZE, 3))
    weight = np.zeros((n, PALETTE_SIZE))
    for i, f in enumerate(features):
        for k, (h, s) in enumerate(f.palette):
            lab[i, k] = srgb_to_lab(np.array(hex_to_rgb(h), dtype=np.float64))
            weight[i, k] = s
    dist = np.zeros((n, n))
    for start in range(0, n, CHUNK):
        rows = slice(start, min(n, start + CHUNK))
        dist[rows] = _emd(lab[rows], weight[rows], lab, weight)
    dist = (dist + dist.T) / 2
    sim = np.exp(-dist / PALETTE_SCALE)
    np.fill_diagonal(sim, 1)
    return sim, np.outer(have, have)


def type_similarity(features: list[DesignFeatures]) -> tuple[np.ndarray, np.ndarray]:
    """Same category scores TYPE_CATEGORY_WEIGHT; the rest is the overlap of the families (Jaccard)."""
    n = len(features)
    have = np.array([f.category is not None or bool(f.families) for f in features])
    sim = np.zeros((n, n))
    for i in range(n):
        for j in range(i, n):
            a, b = features[i], features[j]
            if not (have[i] and have[j]):
                continue
            cat = 1.0 if a.category and a.category == b.category else 0.0
            # Families unknown on one side: no evidence, scored like a weak overlap rather than a full one.
            fam = len(a.families & b.families) / len(a.families | b.families) if a.families and b.families else UNKNOWN_FAMILY
            v = TYPE_CATEGORY_WEIGHT * cat + (1 - TYPE_CATEGORY_WEIGHT) * fam
            sim[i, j] = sim[j, i] = v
    np.fill_diagonal(sim, 1)
    return sim, np.outer(have, have)


def layout_similarity(features: list[DesignFeatures]) -> tuple[np.ndarray, np.ndarray]:
    """1 − (mean absolute difference of ink, whitespace, edges + DARK_MISMATCH if the canvases differ)."""
    n = len(features)
    have = np.array([f.layout is not None for f in features])
    vec = np.array([f.layout if f.layout is not None else (0.0, 0.0, 0.0) for f in features])
    d = np.abs(vec[:, None, :] - vec[None, :, :]).mean(axis=-1) if n else np.zeros((0, 0))
    dark = np.array([1.0 if f.dark else 0.0 for f in features])
    known = np.array([f.dark is not None for f in features])
    d = d + DARK_MISMATCH * np.abs(dark[:, None] - dark[None, :]) * np.outer(known, known)
    sim = np.clip(1 - d, 0, 1)
    np.fill_diagonal(sim, 1)
    return sim, np.outer(have, have)


def _emd(lab_a: np.ndarray, w_a: np.ndarray, lab_b: np.ndarray, w_b: np.ndarray) -> np.ndarray:
    """Entropic EMD for every (row of a, row of b) at once: (m, k, 3), (m, k) × (n, k, 3), (n, k) → (m, n)."""
    cost = np.linalg.norm(lab_a[:, None, :, None, :] - lab_b[None, :, None, :, :], axis=-1)  # m, n, k, k
    kernel = np.exp(-cost / SINKHORN_EPS)
    a = np.broadcast_to(w_a[:, None, :], cost.shape[:3])
    b = np.broadcast_to(w_b[None, :, :], (cost.shape[0], cost.shape[1], cost.shape[3]))
    u = np.ones_like(a)
    v = np.ones_like(b)
    tiny = 1e-300
    for _ in range(SINKHORN_ITERS):
        u = a / np.maximum(np.einsum("mnij,mnj->mni", kernel, v), tiny)
        v = b / np.maximum(np.einsum("mnij,mni->mnj", kernel, u), tiny)
    plan = u[..., :, None] * kernel * v[..., None, :]
    mass = plan.sum(axis=(2, 3))
    return np.divide((plan * cost).sum(axis=(2, 3)), mass, out=np.zeros(mass.shape), where=mass > 0)


def _is_hex(v) -> bool:
    return isinstance(v, str) and len(v) == 7 and v.startswith("#") and all(c in "0123456789abcdefABCDEF" for c in v[1:])
