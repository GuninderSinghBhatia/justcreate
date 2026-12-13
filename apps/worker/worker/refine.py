"""LLM refinement of suggested clusters (COLOR_FONT_TOOLS.md §12.5): after clustering, the model
sees each cluster's name, captions and styles and may flag outliers and near-duplicate clusters,
each with a one-line reason. Clustering stays similarity-driven: the model only edits, within limits
(at most a third of a cluster removed, at least 2 members left, merges only between suggestions)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from .config import Settings
from .llm import UNTRUSTED_RULE, structured

log = logging.getLogger(__name__)

MAX_CAPTIONS = 15  # members listed per cluster
MAX_OUTLIER_SHARE = 1 / 3
MIN_LEFT = 2


class Outlier(BaseModel):
    cluster: int = Field(description="The cluster's index, as given")
    member: int = Field(description="The member's index within that cluster, as given")
    reason: str = Field(description="One line: why it doesn't share the cluster's look")


class Merge(BaseModel):
    clusters: list[int] = Field(description="Two cluster indexes that are the same visual family")
    reason: str = Field(description="One line: what they share")


class Refinement(BaseModel):
    outliers: list[Outlier] = Field(default_factory=list)
    merges: list[Merge] = Field(default_factory=list)


SYSTEM = (
    "You review groups of saved design references that a similarity algorithm suggested for a moodboard tool. "
    "Groups are meant to share a visual style (palette, type, layout, components, motion), not a subject. "
    "Flag only clear cases: a member whose look plainly doesn't fit its group (an outlier), and two groups that are "
    "plainly the same visual family (a merge). Give a one-line reason for each. Return empty lists when the groups "
    "are fine; never reshuffle groups. " + UNTRUSTED_RULE
)


@dataclass
class Edit:
    """What was applied: which members left which cluster, which clusters were folded into which."""
    removed: dict[int, list[str]] = field(default_factory=dict)  # cluster index → reference ids
    merged: dict[int, int] = field(default_factory=dict)  # cluster index → the index it was folded into
    reasons: list[str] = field(default_factory=list)


def refine(settings: Settings, clusters: list[dict]) -> Refinement | None:
    """`clusters`: [{"name", "members": [{"caption", "styles": [...]}]}]. None when no model is set up,
    there is nothing to review, or the call fails (refinement is optional)."""
    if not clusters or not settings.provider_for("naming"):  # on or off: the caller decides (CLUSTER_REFINE)
        return None
    if not any(len(c["members"]) >= 3 for c in clusters) and len(clusters) < 2:
        return None
    lines = []
    for i, c in enumerate(clusters):
        lines.append(f"Cluster {i}: {c['name']}")
        for j, m in enumerate(c["members"][:MAX_CAPTIONS]):
            styles = ", ".join(m.get("styles") or [])
            lines.append(f"  member {j}: {(m.get('caption') or '(no caption)')[:200]}" + (f" | styles: {styles}" if styles else ""))
    try:
        return structured(settings, "naming", SYSTEM, "\n".join(lines), Refinement)
    except Exception as err:  # noqa: BLE001 - refinement is optional: keep the clusters as they are
        log.warning("cluster refinement failed, keeping the suggestions as they are: %s", str(err)[:200])
        return None


def apply(suggestions: list, member_ids: list[list[str]], refinement: Refinement | None) -> Edit:
    """Edits `suggestions` (cluster.Suggestion, in place) as the refinement says, within the limits.
    `member_ids[i]`: the ids of cluster i in the order they were shown to the model. Merged-away
    clusters are left empty (members {}): the caller drops them."""
    edit = Edit()
    if refinement is None:
        return edit
    n = len(suggestions)
    by_cluster: dict[int, list[Outlier]] = {}
    for o in refinement.outliers:
        if 0 <= o.cluster < n and 0 <= o.member < len(member_ids[o.cluster]):
            by_cluster.setdefault(o.cluster, []).append(o)
    for c, outs in by_cluster.items():
        s = suggestions[c]
        allowed = int(len(s.members) * MAX_OUTLIER_SHARE)
        for o in outs[:allowed]:
            ref = member_ids[c][o.member]
            if ref not in s.members or len(s.members) - 1 < MIN_LEFT or len(s.core - {ref}) < MIN_LEFT:
                continue
            s.members.pop(ref)
            s.core.discard(ref)
            edit.removed.setdefault(c, []).append(ref)
            edit.reasons.append(f"outlier in cluster {c}: {o.reason.strip()[:200]}")
    for m in refinement.merges:
        pair = list(dict.fromkeys(i for i in m.clusters if 0 <= i < n))
        if len(pair) != 2:
            continue
        a, b = sorted(pair, key=lambda i: -len(suggestions[i].members))  # fold the smaller into the larger
        a, b = _root(edit, a), _root(edit, b)
        if a == b:
            continue
        keep, gone = suggestions[a], suggestions[b]
        for ref, score in gone.members.items():
            keep.members[ref] = max(score, keep.members.get(ref, 0.0))
        keep.core |= gone.core
        gone.members, gone.core = {}, set()
        edit.merged[b] = a
        edit.reasons.append(f"merged cluster {b} into {a}: {m.reason.strip()[:200]}")
    for line in edit.reasons:
        log.info("refinement: %s", line)
    return edit


def _root(edit: Edit, i: int) -> int:
    while i in edit.merged:
        i = edit.merged[i]
    return i
