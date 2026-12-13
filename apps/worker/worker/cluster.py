"""Board clustering: a blended similarity (image, caption, rare-tag overlap, and the measured design
features: palette, type, layout), reduced with UMAP and grouped with HDBSCAN (min_samples 2–3, kept
only where it is stable across seeds), plus soft multi-membership.

`method="legacy"` is the earlier grouping (HDBSCAN straight on the distance, min_samples=1, one
split of a dominant cluster), kept as the baseline for cluster_eval.

Pure functions (no I/O) so they can be tested on synthetic data.
"""

from __future__ import annotations

import math
import warnings
from collections import Counter
from dataclasses import dataclass, field

import numpy as np
from sklearn.cluster import HDBSCAN

IMAGE_WEIGHT = 0.6  # in join_embeddings: image similarity matters a bit more than caption/tag similarity
# Blend for similarity(). The picture still counts most, but designers group by palette, type and
# layout rather than subject, so the measured design features take 40% (COLOR_FONT_TOOLS.md §12.1).
# `structure` (DINOv2, layout and composition) only exists when STRUCTURE_MODEL is set.
SIM_WEIGHTS = {"image": 0.35, "text": 0.10, "tags": 0.15, "palette": 0.2, "type": 0.1, "layout": 0.1,
               "structure": 0.15}
LEGACY_WEIGHTS = {"image": 0.55, "text": 0.2, "tags": 0.25}
PARTS = tuple(SIM_WEIGHTS)
STRONG_TAG_SHARE = 0.6  # a tag on >= 60% of a cluster's members...
RARE_TAG_SHARE = 0.4  # ...and on < 40% of the board counts as "strong" for multi-membership
REJECTED_OVERLAP = 0.5  # suggestions this similar to a rejected cluster are not shown again
PROTECTED_OVERLAP = 0.6  # ...or to an accepted / user cluster (already covered)
SPLIT_SHARE = 0.45  # legacy: a cluster holding more of the board than this is split once
UMAP_MIN = 12  # smaller boards are grouped on the distance itself (UMAP needs neighbours to work with)
UMAP_DIMS = 15
UMAP_NEIGHBOURS = 15
SEEDS = 5  # UMAP runs; a pair counts as together when it shares a cluster in STABLE_SHARE of them
STABLE_SHARE = 0.8  # 4 of 5
# HDBSCAN's cluster selection after UMAP. "eom" (default): on synthetic boards (chained, uneven and
# near-touching families) UMAP + eom beat the legacy grouping on all three, while "leaf" split real
# families into fragments (ARI below legacy). CLUSTER_SELECTION=leaf to compare on hand-labelled boards.
SELECTION = "eom"
COHESION = 0.5  # a member under half the typical closeness to its cluster is an outlier UMAP pulled in
LEARN_MIN_PAIRS = 50  # labelled pairs (from accepted / user / rejected clusters) before weights are fitted
LEARN_MIN_CLASS = 10  # ...with at least this many on each side


@dataclass
class Suggestion:
    members: dict[str, float]  # reference_id -> similarity to the cluster (0..1)
    core: set[str] = field(default_factory=set)  # members HDBSCAN assigned (before soft membership)


def join_embeddings(image: np.ndarray | None, text: np.ndarray | None, image_weight: float = IMAGE_WEIGHT) -> np.ndarray:
    """Weighted concat of normalised image and text vectors, normalised again."""
    parts = []
    if image is not None:
        parts.append(_unit(image) * np.sqrt(image_weight))
    else:
        parts.append(np.zeros_like(text))
    if text is not None:
        parts.append(_unit(text) * np.sqrt(1 - image_weight))
    else:
        parts.append(np.zeros_like(image))
    return _unit(np.concatenate(parts))


Parts = dict[str, tuple[np.ndarray, np.ndarray]]  # part → (similarity rescaled to the board, mask of pairs that have it)


def part_similarities(images: list[np.ndarray | None], texts: list[np.ndarray | None], tags: list[list[str]],
                      features: list | None = None, structures: list[np.ndarray | None] | None = None) -> Parts:
    """Each part's pairwise similarity, rescaled to this board's own spread, with the mask of pairs
    where both references have it. `features`: features.DesignFeatures per reference (palette,
    type, layout); `structures`: DINOv2 vectors. Parts nobody has are left out."""
    from . import features as feat

    parts: Parts = {}
    for key, vectors in (("image", images), ("text", texts), ("structure", structures)):
        if vectors is None:
            continue
        have = np.array([v is not None for v in vectors])
        if not have.any():
            continue
        dim = next(v for v in vectors if v is not None).shape[0]
        m = np.array([_unit(v) if v is not None and v.shape[0] == dim else np.zeros(dim) for v in vectors])
        have &= np.array([v is not None and v.shape[0] == dim for v in vectors])
        parts[key] = (m @ m.T, np.outer(have, have))
    has_tags = np.array([bool(ts) for ts in tags])
    parts["tags"] = (tag_similarity(tags), np.outer(has_tags, has_tags))
    if features is not None:
        for key, fn in (("palette", feat.palette_similarity), ("type", feat.type_similarity),
                        ("layout", feat.layout_similarity)):
            sim, mask = fn(features)
            if mask.any():
                parts[key] = (sim, mask)
    # Each part on its own scale first: CLIP similarities sit high and close together, tag overlap
    # mostly low. Blending raw values would make a pair compared on fewer parts look closer than the
    # rest, and such references would chain unrelated families together.
    return {k: (_rescale(s, m), m) for k, (s, m) in parts.items() if m.any()}


def blend(parts: Parts, weights: dict[str, float] | None = None) -> np.ndarray:
    """Weighted mean of the parts each pair has (a missing part drops out, the rest are reweighted),
    rescaled to the board's spread."""
    weights = weights or SIM_WEIGHTS
    n = len(next(iter(parts.values()))[0])
    total = np.zeros((n, n))
    weight = np.zeros((n, n))
    for key, (part, mask) in parts.items():
        w = weights.get(key, 0.0)
        total += w * part * mask
        weight += w * mask
    s = np.divide(total, weight, out=np.zeros((n, n)), where=weight > 0)
    return _rescale(s)


def similarity(images: list[np.ndarray | None], texts: list[np.ndarray | None], tags: list[list[str]],
               features: list | None = None, structures: list[np.ndarray | None] | None = None,
               weights: dict[str, float] | None = None) -> np.ndarray:
    """Pairwise similarity in 0..1, rescaled to this board's own spread.

    Each pair blends what both references have (image, caption embedding, tags weighted by how rare
    they are on the board, palette, type, layout); a missing part drops out and the rest are
    reweighted. Pass None / [] for a reference whose caption and tags are only a fallback, so it is
    compared on its picture alone.
    """
    return blend(part_similarities(images, texts, tags, features, structures), weights)


def pair_labels(ids: list[str], positive_groups: list[set[str]], negative_groups: list[set[str]]) -> list[tuple[int, int, int]]:
    """(i, j, 1 | 0) from what the user decided: two members of one accepted / user cluster belong
    together; members of two different ones don't; two members of a rejected cluster don't either
    (unless a kept cluster says they do)."""
    index = {r: i for i, r in enumerate(ids)}
    pos: set[tuple[int, int]] = set()
    groups = [sorted(index[r] for r in g if r in index) for g in positive_groups]
    for g in groups:
        pos.update((a, b) for x, a in enumerate(g) for b in g[x + 1:])
    neg: set[tuple[int, int]] = set()
    for x, g in enumerate(groups):
        for h in groups[x + 1:]:
            neg.update((min(a, b), max(a, b)) for a in g for b in h if a != b)
    for g in negative_groups:
        idx = sorted(index[r] for r in g if r in index)
        neg.update((a, b) for x, a in enumerate(idx) for b in idx[x + 1:])
    neg -= pos
    return [(a, b, 1) for a, b in sorted(pos)] + [(a, b, 0) for a, b in sorted(neg)]


PairRow = tuple[dict[str, float], int]  # the part similarities a labelled pair has, and 1 (same cluster) / 0


def pair_rows(parts: Parts, labels: list[tuple[int, int, int]]) -> list[PairRow]:
    """Each labelled pair as {part: similarity} (only the parts both references have) and its label.
    Rows from several boards can be fitted together: every part is on its board's own 0..1 scale."""
    return [({k: float(sim[i, j]) for k, (sim, mask) in parts.items() if mask[i, j]}, y) for i, j, y in labels]


def learn_weights(parts: Parts, labels: list[tuple[int, int, int]]) -> dict[str, float] | None:
    """Blend weights fitted on the user's own decisions on one board (see fit_weights)."""
    return fit_weights(pair_rows(parts, labels))


def fit_weights(rows: list[PairRow]) -> dict[str, float] | None:
    """Blend weights fitted on the user's own decisions (COLOR_FONT_TOOLS.md §12.4): a logistic
    regression from the part similarities to "same cluster"; its positive coefficients, summed to 1,
    are the weights. None until there are enough labelled pairs of both kinds, or if nothing fits."""
    from sklearn.linear_model import LogisticRegression

    ys = [y for _, y in rows]
    if len(rows) < LEARN_MIN_PAIRS or min(ys.count(0), ys.count(1)) < LEARN_MIN_CLASS:
        return None
    keys = sorted({k for values, _ in rows for k in values})
    if not keys:
        return None
    columns = []
    for k in keys:
        have = np.array([k in values for values, _ in rows])
        values = np.array([values.get(k, 0.0) for values, _ in rows])
        # A pair without the part gets the part's mean over the labelled pairs: no evidence either way.
        fill = float(values[have].mean()) if have.any() else 0.5
        columns.append(np.where(have, values, fill))
    x = np.stack(columns, axis=1)
    try:
        model = LogisticRegression(class_weight="balanced", C=1.0, max_iter=1000).fit(x, np.array(ys))
    except ValueError:
        return None
    coef = np.clip(model.coef_[0], 0, None)
    if coef.sum() <= 0:
        return None
    return {k: round(float(c / coef.sum()), 4) for k, c in zip(keys, coef)}


def tag_similarity(tags: list[list[str]]) -> np.ndarray:
    """Cosine over tag sets with IDF weights: sharing a rare tag means more than sharing a common one."""
    docs = [{t.strip().lower() for t in ts if t and t.strip()} for ts in tags]
    n = len(docs)
    df = Counter(t for d in docs for t in d)
    idf = {t: math.log((1 + n) / (1 + c)) + 1 for t, c in df.items()}
    norms = [math.sqrt(sum(idf[t] ** 2 for t in d)) for d in docs]
    out = np.zeros((n, n))
    for i in range(n):
        for j in range(i, n):
            if docs[i] and docs[j]:
                v = sum(idf[t] ** 2 for t in docs[i] & docs[j]) / (norms[i] * norms[j])
                out[i, j] = out[j, i] = v
    return out


def suggest_clusters(ids: list[str], vectors: np.ndarray, tags: dict[str, list[str]] | None = None,
                     min_cluster_size: int | None = None, method: str = "umap") -> list[Suggestion]:
    """Clusters plain embedding vectors (cosine), with tags as the soft-membership signal."""
    sim = _rescale(np.clip(np.array([[float(a @ b) for b in vectors] for a in vectors]), -1, 1))
    return suggest_from_similarity(ids, sim, tags, min_cluster_size, method=method)


def suggest_from_similarity(ids: list[str], sim: np.ndarray, tags: dict[str, list[str]] | None = None,
                            min_cluster_size: int | None = None, method: str = "umap",
                            seeds: int = SEEDS, selection: str = SELECTION) -> list[Suggestion]:
    """Groups references; outliers and unstable references stay unclustered. A reference can also
    join other clusters (up to half the core's size, closest first) when it is as close to one as
    its weakest real member, or shares a strong tag.

    method "umap": UMAP (precomputed distance) then HDBSCAN with min_samples 2–3 (`selection`: eom
    or leaf), run with `seeds` seeds; only members that stay with their cluster in 4 of 5 runs are
    kept (§12.2).
    "legacy": HDBSCAN on the distance with min_samples=1, then one split of a dominant cluster."""
    n = len(ids)
    if n < 4:
        return []
    size = min_cluster_size or default_min_size(n)
    split = _legacy_groups(sim, size) if method == "legacy" else _stable_groups(sim, size, seeds, selection)

    tags = tags or {}
    board_tag_share = _tag_share(ids, tags)
    suggestions: list[Suggestion] = []
    for idx in split:
        closeness = sim[:, idx].mean(axis=1)  # mean similarity to the cluster's members
        core = {ids[i] for i in idx}
        members = {ids[i]: float(closeness[i]) for i in idx}
        weakest = float(closeness[idx].min())
        cluster_tags = _tag_share([ids[i] for i in idx], tags)
        strong = {t for t, share in cluster_tags.items() if share >= STRONG_TAG_SHARE and board_tag_share.get(t, 0) < RARE_TAG_SHARE}
        extra = [i for i, ref in enumerate(ids)
                 if ref not in members and (closeness[i] >= weakest or strong.intersection(tags.get(ref, [])))]
        # Closest first, and at most half as many as the core: a small cluster must not absorb the board.
        for i in sorted(extra, key=lambda i: -closeness[i])[:max(1, len(idx) // 2)]:
            members[ids[i]] = float(closeness[i])
        suggestions.append(Suggestion(members=members, core=core))

    suggestions.sort(key=lambda s: -len(s.members))
    return suggestions


@dataclass
class StyleGroup:
    style: str  # styles.STYLES key
    suggestion: Suggestion


def style_groups(ids: list[str], calls: list[list[tuple[str, float]]], min_size: int = 2) -> list[StyleGroup]:
    """References grouped by named design style: a reference's top style makes it a core member,
    a close second style a soft one. Styles with fewer than `min_size` references (or no core
    member) don't make a cluster; those references are left for similarity clustering."""
    by_style: dict[str, Suggestion] = {}
    for ref, picks in zip(ids, calls):
        for rank, (key, score) in enumerate(picks):
            s = by_style.setdefault(key, Suggestion(members={}))
            s.members[ref] = score
            if rank == 0:
                s.core.add(ref)
    groups = [StyleGroup(k, s) for k, s in by_style.items() if len(s.members) >= min_size and s.core]
    groups.sort(key=lambda g: (-len(g.suggestion.core), -len(g.suggestion.members)))
    return groups


def default_min_size(n: int) -> int:
    """3 on small boards (a moodboard of 20 has a few small families), growing slowly with size."""
    return max(3, min(8, n // 15 + 2))


def filter_known(suggestions: list[Suggestion], rejected: list[set[str]], protected: list[set[str]]) -> list[Suggestion]:
    """Drops suggestions the user already rejected or already has as an accepted/own cluster."""
    kept = []
    for s in suggestions:
        group = set(s.members)
        if any(jaccard(group, r) >= REJECTED_OVERLAP for r in rejected):
            continue
        if any(jaccard(group, p) >= PROTECTED_OVERLAP for p in protected):
            continue
        kept.append(s)
    return kept


def fallback_name(member_tags: list[list[str]]) -> str:
    """Name from the most common tags, used when no LLM is configured."""
    counts = Counter(t for tags in member_tags for t in dict.fromkeys(tags))
    top = [t for t, _ in counts.most_common(2)]
    return " · ".join(t.title() for t in top) if top else "Untitled cluster"


def jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a or b else 0.0


def min_samples_for(n: int) -> int:
    """2 on small boards, 3 from 40 references: enough that one loose pair can't chain two families."""
    return 2 if n < 40 else 3


def umap_available() -> bool:
    try:
        import umap  # noqa: F401
    except ImportError:
        return False
    return True


def _hdbscan(sim: np.ndarray, size: int) -> list[np.ndarray]:
    """Legacy grouping: HDBSCAN straight on the distance, min_samples=1."""
    if len(sim) < size:
        return []
    labels = HDBSCAN(min_cluster_size=size, min_samples=1, metric="precomputed", copy=True).fit_predict(_distance(sim))
    return _label_groups(labels)


def _legacy_groups(sim: np.ndarray, size: int) -> list[np.ndarray]:
    n = len(sim)
    out: list[np.ndarray] = []
    for g in _hdbscan(sim, size):
        if len(g) > max(2 * size, SPLIT_SHARE * n):
            parts = _hdbscan(sim[np.ix_(g, g)], size)
            if len(parts) >= 2:
                out.extend(g[p] for p in parts)
                continue
        out.append(g)
    return out


def _stable_groups(sim: np.ndarray, size: int, seeds: int, selection: str = SELECTION) -> list[np.ndarray]:
    """UMAP → HDBSCAN per seed; clusters of the most typical run, minus the members that don't stay
    with the rest in STABLE_SHARE of the runs. Without umap (the desktop bundle) or on small boards,
    one deterministic HDBSCAN on the distance with the same min_samples and selection."""
    n = len(sim)
    if n < size:
        return []
    dist = _distance(sim)
    ms = min(min_samples_for(n), size)
    if n < UMAP_MIN or not umap_available():
        labels = HDBSCAN(min_cluster_size=size, min_samples=ms, metric="precomputed",
                         cluster_selection_method=selection, copy=True).fit_predict(dist)
        return _label_groups(labels)

    runs = [_umap_labels(dist, size, ms, seed, selection) for seed in range(max(1, seeds))]
    together = np.zeros((n, n))
    for labels in runs:
        same = (labels[:, None] == labels[None, :]) & (labels[:, None] >= 0)
        together += same
    together /= len(runs)
    # The run that agrees most with the others is the base; its clusters are then trimmed to the
    # members that stay with the rest of the cluster across runs.
    from sklearn.metrics import adjusted_rand_score

    best = max(range(len(runs)), key=lambda r: sum(adjusted_rand_score(runs[r], o) for o in runs))
    out = []
    for g in _label_groups(runs[best]):
        keep = list(g)
        while len(keep) > 1:
            sub = together[np.ix_(keep, keep)]
            stay = (sub.sum(axis=1) - 1) / (len(keep) - 1)  # without itself
            worst = int(np.argmin(stay))
            if stay[worst] >= STABLE_SHARE:
                break
            keep.pop(worst)
        keep = _cohesive(sim, keep)
        if len(keep) >= max(2, size - 1):
            out.append(np.array(sorted(keep)))
    return out


def _cohesive(sim: np.ndarray, keep: list[int]) -> list[int]:
    """UMAP gives every point neighbours, so a reference alike to nothing still lands next to some
    cluster. Back in the real similarities, members far less close to the rest than the cluster's
    typical member (under COHESION × its median) are dropped, the worst first."""
    keep = list(keep)
    while len(keep) > 2:
        sub = sim[np.ix_(keep, keep)]
        close = (sub.sum(axis=1) - np.diag(sub)) / (len(keep) - 1)
        worst = int(np.argmin(close))
        if close[worst] >= COHESION * float(np.median(close)):
            break
        keep.pop(worst)
    return keep


def _umap_labels(dist: np.ndarray, size: int, min_samples: int, seed: int, selection: str = SELECTION) -> np.ndarray:
    from umap import UMAP

    n = len(dist)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # n_jobs overridden by the seed; disconnected-graph notices
        emb = UMAP(n_components=min(UMAP_DIMS, n - 2), n_neighbors=min(UMAP_NEIGHBOURS, n - 1), metric="precomputed",
                   min_dist=0.0, random_state=seed, init="random" if n < 30 else "spectral").fit_transform(dist)
    return HDBSCAN(min_cluster_size=size, min_samples=min_samples, cluster_selection_method=selection,
                   copy=True).fit_predict(emb)


def _distance(sim: np.ndarray) -> np.ndarray:
    dist = np.clip(1 - sim, 0, None)
    dist = (dist + dist.T) / 2
    np.fill_diagonal(dist, 0)
    return dist


def _label_groups(labels: np.ndarray) -> list[np.ndarray]:
    return [np.where(labels == label)[0] for label in sorted(set(labels.tolist()) - {-1})]


def _rescale(s: np.ndarray, mask: np.ndarray | None = None) -> np.ndarray:
    """Stretch the off-diagonal spread (of the pairs in `mask`) to 0..1, so a board whose
    references are all fairly alike (one palette, one medium) still separates into families."""
    n = len(s)
    if n < 3:
        return s
    iu = np.triu_indices(n, 1)
    off = s[iu] if mask is None else s[iu][mask[iu]]
    if len(off) < 2:
        return s
    lo, hi = np.percentile(off, 5), np.percentile(off, 98)
    out = np.clip((s - lo) / (hi - lo), 0, 1) if hi > lo else np.ones_like(s)
    np.fill_diagonal(out, 1)
    return out


def _tag_share(ids: list[str], tags: dict[str, list[str]]) -> dict[str, float]:
    if not ids:
        return {}
    counts = Counter(t for ref in ids for t in set(tags.get(ref, [])))
    return {t: c / len(ids) for t, c in counts.items()}


def _unit(v: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(v)
    return v / norm if norm else v
