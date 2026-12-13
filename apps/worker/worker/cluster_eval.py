"""Clustering eval (COLOR_FONT_TOOLS.md §13): hand-grouped boards against what clustering suggests,
for the earlier algorithm (baseline) and each change alone, so the gain per change shows.

Labels file (JSON), one entry per hand-grouped board:

    {"boards": [{"board": "<board id, or name in the local store>",
                 "groups": {"<reference id>": "<family name>", "<reference id>": null, ...}}]}

A reference left out of `groups` isn't scored; `null` / "" = belongs to no family (noise).
`python -m worker cluster-eval --template <board>` prints a file to fill in: every reference with its
caption, grouped as the board's accepted and own clusters already say.

Metrics per board and on average:
- ari           adjusted Rand index of the cluster cores against the hand groups (noise = singletons)
- unclustered   share of references in a hand family that no suggestion contains
- chaining      share of suggestions whose core holds 2+ hand families with 2+ members each
- clusters      number of suggestions
The live accept rate is `python -m worker eval` (kept or renamed share of decided AI clusters).

Runs are dry: nothing is suggested or renamed. Two things are written, both what a real run would do
anyway: references whose stored vectors are from another CLIP_MODEL are embedded again, and layout
metrics are measured for references analysed before they existed. To try an embedder (§12.3), run
with CLIP_MODEL / CLIP_PRETRAINED or STRUCTURE_MODEL set and compare.
"""

from __future__ import annotations

import json
from collections import Counter

from sklearn.metrics import adjusted_rand_score

VARIANTS = {
    "baseline": {"method": "legacy", "design_features_on": False, "learn": False, "refine_on": False},
    "umap": {"method": "umap", "design_features_on": False, "learn": False, "refine_on": False},
    "design": {"method": "legacy", "design_features_on": True, "learn": False, "refine_on": False},
    "umap+design": {"method": "umap", "design_features_on": True, "learn": False, "refine_on": False},
    "learned": {"method": "umap", "design_features_on": True, "learn": True, "refine_on": False},
    # One LLM call per board: only with --refine.
    "refine": {"method": "umap", "design_features_on": True, "learn": True, "refine_on": True},
}
# The same without the style pass (§15: is the LLM-first style grouping still needed?). With it,
# styles claim most references and the similarity step only sees the rest, so these show what
# each similarity change does on the whole board.
VARIANTS.update({f"{name}/nostyle": {**kw, "style_pass": False} for name, kw in list(VARIANTS.items())})
DEFAULT_VARIANTS = ["baseline", "umap", "design", "umap+design", "learned",
                    "baseline/nostyle", "umap/nostyle", "design/nostyle", "umap+design/nostyle", "learned/nostyle"]
CHAIN_MIN = 2  # a second hand family counts in a core from this many members (one stray is an outlier)


def score(truth: dict[str, str | None], cores: list[set[str]], members: list[set[str]] | None = None) -> dict:
    """`truth`: reference → family (None = noise); `cores` / `members`: per suggestion."""
    members = members if members is not None else cores
    refs = list(truth)
    if not refs:
        return {"ari": None, "unclustered": None, "chaining": None, "clusters": len(cores)}
    family = {r: (f or None) for r, f in truth.items()}
    true = [family[r] if family[r] else f"noise:{r}" for r in refs]
    pred = []
    for r in refs:
        hit = next((i for i, c in enumerate(cores) if r in c), None)
        pred.append(f"c{hit}" if hit is not None else f"noise:{r}")
    in_family = [r for r in refs if family[r]]
    covered = set().union(*members) if members else set()
    unclustered = sum(1 for r in in_family if r not in covered) / len(in_family) if in_family else 0.0
    chained = 0
    for c in cores:
        counts = Counter(family[r] for r in c if r in family and family[r])
        if sum(1 for n in counts.values() if n >= CHAIN_MIN) >= 2:
            chained += 1
    return {"ari": round(float(adjusted_rand_score(true, pred)), 4), "unclustered": round(unclustered, 4),
            "chaining": round(chained / len(cores), 4) if cores else 0.0, "clusters": len(cores)}


def run(worker, user_id: str, boards: list[tuple[str, dict]], variants: list[str]) -> dict:
    """`boards`: (board id, reference → family). Returns {variant: {"boards": {...}, "mean": {...}}}."""
    out = {}
    for name in variants:
        per_board = {}
        for board_id, truth in boards:
            plan = worker.plan_clusters(user_id, board_id, name=False, **VARIANTS[name])
            named = plan.named if plan else []
            per_board[board_id] = {
                **score(truth, [set(s.core) for s, _, _ in named], [set(s.members) for s, _, _ in named]),
                "weights": plan.weights if plan else None,
            }
        out[name] = {"boards": per_board, "mean": _mean(per_board.values())}
    return out


def template(db, user_id: str, board_id: str) -> dict:
    """A labels file to fill in by hand: every reference on the board, with its caption, in the
    family of the accepted / own cluster it is in (else null)."""
    items = [i["reference_id"] for i in db.select("board_items", {"board_id": f"eq.{board_id}", "select": "reference_id"})]
    captions = {a["reference_id"]: a.get("caption") for a in db.select("analyses", {
        "reference_id": f"in.({','.join(items)})", "select": "reference_id,caption"})} if items else {}
    family: dict[str, str] = {}
    for c in db.select("clusters", {"board_id": f"eq.{board_id}", "select": "name,status,source,cluster_members(reference_id)"}):
        if c["status"] == "accepted" or c["source"] == "user":
            for m in c["cluster_members"]:
                family.setdefault(m["reference_id"], c["name"])
    return {"boards": [{"board": board_id, "groups": {r: family.get(r) for r in items},
                        "captions": {r: captions.get(r) for r in items}}]}


def load(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    boards = data.get("boards") if isinstance(data, dict) else None
    if not isinstance(boards, list) or not all(isinstance(b, dict) and isinstance(b.get("groups"), dict) for b in boards):
        raise ValueError('labels file must be {"boards": [{"board": "...", "groups": {"<reference id>": "<family>"}}]}')
    return boards


def _mean(rows) -> dict:
    rows = list(rows)
    out = {}
    for key in ("ari", "unclustered", "chaining", "clusters"):
        values = [r[key] for r in rows if r.get(key) is not None]
        out[key] = round(sum(values) / len(values), 4) if values else None
    return out
