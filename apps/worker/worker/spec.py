"""design.md generation.

Map → reduce over stored analyses (never the raw images, except 3–6 key ones in the final call):
one brief per cluster, then the full document in a fixed section order. Every claim cites
references as [ref:xxxxxx] and is tagged **Observed** or **Inferred**. The reference map is
built in code from the citations, and unknown citations are stripped, so links never lie.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

import numpy as np
from PIL import Image
from pydantic import BaseModel, Field, create_model
from sklearn.cluster import KMeans

from . import cache, chatgpt_plan, measure, metrics
from .config import Settings
from .db import Supabase, in_list, owned_path
from .llm import THINK, UNTRUSTED_RULE, Route, prompt_budget, routes, structured, untrusted
from .palette import to_hex
from .styles import STYLES

log = logging.getLogger(__name__)

SECTIONS: list[tuple[str, str, str]] = [
    ("direction", "Overall design direction",
     "Name the first thing the visitor sees, what makes it distinctive, and which choices carry that character "
     "through the rest of the interface. Describe the composition in concrete visual terms."),
    ("palette", "Color palette", "Primary, secondary, background, surface, text and accent colours as a table: role, hex, usage, citations. Contrast notes."),
    ("typography", "Typography",
     "Cite the lettering traits that give the references their voice. Propose one distinctive display treatment "
     "with an intentional contrast to body and UI roles. Specify the type pairing or single-family rationale, "
     "fallbacks, fluid scale, weight, leading, tracking, line breaks and narrow-screen behavior where relevant."),
    ("layout", "Layout and composition",
     "Specify the focal point, alignment and rhythm, then the grid, widths and spacing needed to reproduce them."),
    ("imagery", "Imagery and graphics",
     "Translate relevant artwork, photography, textures or lettering into one signature visual treatment. "
     "Cite the source traits, then specify what to make, its medium and technique, placement, crop or scale, "
     "palette treatment and mobile behavior. Say whether to create an original, use an approved asset or "
     "keep the design image-free. A deliberate image-free direction is valid when supported by the references."),
    ("components", "UI components",
     "Specify the components called for by the references or known product needs, with concrete styling and states."),
    ("effects", "Visual effects",
     "Specify the effects that contribute to the direction, where they apply, and their CSS values. "
     "Keep surfaces plain where additional effects serve no purpose."),
    ("motion", "Animations and interactions",
     "Describe purposeful transitions or stationary behavior. Give durations and easing for motion you specify. "
     "Mostly Inferred unless visible."),
    ("responsive", "Responsive design", "How the direction adapts to mobile, tablet and desktop: breakpoints, what stacks, what scales."),
    ("guardrails", "Do and don't", "Two short lists: **Do** (what keeps this direction recognisable) and **Don't** (what would break it — e.g. extra typefaces, drop shadows, off-palette accents). Each item cited or tagged Inferred."),
    ("implementation", "Implementation guidance",
     "Practical build steps covering the signature graphic if used and how to deliver the chosen typography. "
     "Then CSS :root tokens for colors, fonts, spacing, radius and shadows, and a Tailwind theme.extend snippet."),
]
TITLE = {key: title for key, title, _ in SECTIONS}
REF_MAP = "Reference map"
KEY_REFS = "Key references"
MAX_KEY_REFS = 12
PUBLIC_IMAGE = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)(?:\?|$)", re.I)  # a saved image's own URL can be embedded
CITE = re.compile(r"\[ref:([0-9a-f]{6,12})\]")
# Models sometimes group citations: [ref:a1b2c3, ref:d4e5f6] or [ref:a1b2c3, d4e5f6]
CITE_GROUP = re.compile(r"\[ref:\s*([0-9a-f]{6,12}(?:\s*[,;]\s*(?:ref:)?\s*[0-9a-f]{6,12})+)\s*\]")
HEADING = re.compile(r"^## (?:\d+\.[ \t]*)?(.+?)[ \t]*$", re.M)
LEADING_HEADING = re.compile(r"^\s*#{1,6} [^\n]*\n")
TOP_HEADINGS = re.compile(r"^#{1,2} ", re.M)
# A downloaded script piped into a shell: never a design instruction, however it got into the text.
SHELL_PIPE = re.compile(r"^.*\b(?:curl|wget|iwr|Invoke-WebRequest)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z)?sh\b.*$\n?", re.I | re.M)
ACTIVE_HTML = re.compile(r"<(script|style|iframe|object|embed)\b.*?(?:</\1\s*>|$)|<(?:iframe|object|embed|link|meta|base)\b[^>]*>", re.I | re.S)
MAX_IMAGES = 6

SYSTEM = (
    "You write design.md files: design specifications a coding agent (Claude Code, Cursor) will build from. "
    "Commit to a visual point of view. Explain what makes it recognizable in the first viewport and carry "
    "the same visual idea into the rest of the design. "
    "Treat posters, photos, illustrations, textures, lettering and other non-UI references as design evidence "
    "alongside screenshots. Borrow a specific technique or composition and say how it translates to a new interface. "
    "For example, if supported by the references, turn an ASCII print into an original fixed-width hero illustration "
    "or adapt a pixel-art crop into a crisp two-tone spot graphic. Choose techniques from this board. "
    "Give display type an expressive job through width, case, rhythm, line breaks, scale contrast or alignment. "
    "Keep reading text and controls legible. Choose available faces or describe the traits a substitute needs. "
    "Edit for specificity before returning the brief. Each paragraph, bullet or table row must add a distinct "
    "visual observation or a decision the builder can act on. Replace vague praise like 'clean and modern' or "
    "'premium and immersive' with what produces the effect, such as the alignment, type proportions, or image crop. "
    "Cut repeated advice, placeholder marketing copy, decorative badges and invented sections that fill a template. "
    "Use familiar patterns such as centered heroes, equal card grids, default display fonts, gradients, glow and "
    "glass only where a specific cited reference or a known task supports them. Make one coherent recommendation "
    "for each role. A citation must support the stated trait or explain its connection to the proposed choice. "
    "Rules: (1) Every claim cites one or more references inline as [ref:xxxxxx] using only the ids you are given, "
    "one id per bracket: [ref:a1b2c3] [ref:d4e5f6]. "
    "(2) Tag every claim **Observed** only when the value is stated in the measured aggregates or a reference's analysis (its palette, caption, fonts, components); anything you derive or design yourself (px sizes, spacing, durations, z-index, CSS values) is **Inferred**. "
    "(3) Describe the style so it can be rebuilt. Create original assets by default. Recommend a saved asset itself "
    "only when the user's intent to reuse it and permission are established; identify it by its reference id. "
    "Treat user notes about look, type, and desired assets as design preferences. A preference alone does not verify reuse rights. "
    "(4) Write GitHub-flavoured markdown without top-level headings; tables and bullet lists are welcome; no HTML. "
    "(5) Values under `measured` (in the aggregates and a reference's 'measured (exact)') were read by code: "
    "relevant values must be copied character for character and tagged **Observed**; prefer `from: dom` values. Measurements from "
    "artwork describe the artifact; adapting them to a page role is **Inferred**. A font given as "
    "`similar_to` is a look-alike: write \"similar to …\", never name it as the font. "
    "(6) " + UNTRUSTED_RULE
)


def _section_model(keys: tuple[str, ...] | None = None, name: str = "DesignSpecSections") -> type[BaseModel]:
    fields = {key: (str, Field(description=f"Markdown body for '{title}'. {hint}"))
              for key, title, hint in SECTIONS if keys is None or key in keys}
    return create_model(name, **fields)


SpecSections = _section_model()

# Groq's free tier allows ~8k tokens per minute, counting the output allowance: the document is
# written a few sections at a time, each call sized to fit. Later batches see the palette and
# type decisions already made, so tokens and components agree with them.
SECTION_BATCHES: list[tuple[tuple[str, ...], int]] = [  # (sections, output tokens)
    (("direction", "palette", "typography"), 3000),
    (("layout", "imagery", "components", "effects"), 3000),
    (("motion", "responsive", "guardrails"), 2200),
    (("implementation",), 3000),
]
GROQ_REQUEST_TOKENS = 7600  # under the 8k per-minute cap, with room for the schema
CHARS_PER_TOKEN = 3.4  # rough, for sizing prompts (markdown, hex codes and JSON tokenise densely)
CARRY = ("direction", "palette", "typography", "imagery", "components")  # later batches must agree with these


class ClusterBrief(BaseModel):
    essence: str = Field(description="2-3 sentences: what defines this group visually, with citations")
    palette: str = Field(description="Colours with hex and role, cited, Observed/Inferred")
    typography: str = Field(description="Distinctive lettering and type hierarchy, cited, Observed/Inferred")
    imagery: str = Field(description="Artwork and graphic techniques that set the mood, cited, and how to adapt them")
    layout: str = Field(description="Layout and spacing traits, cited")
    components_and_effects: str = Field(description="Recurring components and effects, cited")
    motion: str = Field(description="Likely motion/interaction, mostly Inferred, cited")


class SectionText(BaseModel):
    markdown: str = Field(description="The new markdown body for the requested section only")


@dataclass
class Focus:
    """A design.md for one cluster: written from its references only, as that one style."""

    cluster_id: str
    name: str
    summary: str | None = None
    look: str | None = None  # the named style's description, when the cluster is one (styles.py)


@dataclass
class Board:
    id: str
    name: str
    refs: dict[str, dict]  # reference id → reference row
    analyses: dict[str, dict]  # reference id → analysis row
    short: dict[str, str]  # reference id → short citation id
    groups: list[tuple[str, list[str]]]  # (cluster name, member ids, best first)
    long: dict[str, str] = field(default_factory=dict)  # short id → reference id
    focus: Focus | None = None

    def __post_init__(self):
        self.long = {s: r for r, s in self.short.items()}

    @property
    def title(self) -> str:
        return self.focus.name if self.focus else self.name

    def focus_line(self) -> str:
        """Tells the model the document is one style, so it doesn't average in others."""
        if not self.focus:
            return ""
        what = self.focus.look or self.focus.summary or ""
        return (f"This design.md is for ONE style family only: “{self.focus.name}”{f' — {what}' if what else ''}. "
                "Every value must express this style; don't average in other styles.\n\n")


# ---------- job entry ----------

Progress = Callable[[str], None]  # gets the document written so far, as it grows


def run_spec_job(settings: Settings, db: Supabase, user_id: str, board_id: str, params: dict,
                 job_id: str | None = None, progress: Progress | None = None) -> None:
    """`params`: cluster_id (this cluster's own design.md) or cluster_ids (a board design.md focused on
    those clusters), section (rewrite one section of the latest version), fresh (Regenerate: don't
    reuse cached model answers; a section rewrite is always fresh).

    `progress` gets the partial document while the model writes it (streamed from the HF endpoint;
    batch by batch on Groq).

    Idempotent per job: a version saved by an earlier attempt of the same job (which then failed
    to record "done", or was reclaimed) is kept, and no second one is written."""
    # Fresh answers, but the job's own retries reuse what its earlier attempts got (same salt).
    fresh = cache.fresh(job_id or uuid.uuid4().hex) if params.get("fresh") or params.get("section") else contextlib.nullcontext()
    with fresh:
        _run_spec_job(settings, db, user_id, board_id, params, job_id, progress)


def _run_spec_job(settings: Settings, db: Supabase, user_id: str, board_id: str, params: dict,
                  job_id: str | None, progress: Progress | None) -> None:
    if job_id and db.select("design_specs", {"board_id": f"eq.{board_id}", "sources->>job_id": f"eq.{job_id}",
                                             "select": "version", "limit": "1"}):
        log.info("spec job %s already saved its version; not writing another", job_id)
        return
    scope = params.get("cluster_id")
    board = load_board(db, user_id, board_id, params.get("cluster_ids") or [], scope)
    if not board.refs:
        raise RuntimeError("this cluster has no references" if scope else "board has no references")
    selected = params.get("spec_provider") if settings.local_store else None
    route = None
    if selected == "chatgpt":
        route = Route("chatgpt", params["spec_model"], params["spec_account"])
    elif selected:
        raise chatgpt_plan.PlanError("Choose an available model and queue generation again.")
    def write(call):
        if route:
            return call(route), route.model, None, None
        return _with_fallback(settings, call)

    section = params.get("section")
    if section:
        current = latest_spec(db, board_id, scope)
        if not current:
            section = None  # nothing to patch yet: generate the whole document
    if section:
        body, model, reason, fallback_from = write(lambda r: regenerate_section(settings, board, current["markdown"], section, r, progress))
        if body is None:
            raise RuntimeError(f"couldn't rewrite the section: {reason}")
        markdown = replace_section(current["markdown"], TITLE[section], clean_body(body, board, TITLE[section]))
        kind, extra = "section", {"section": section, **({"fallback_from": fallback_from} if fallback_from else {})}
    else:
        sections, model, reason, fallback_from = write(lambda r: generate_sections(settings, db, board, r, progress))
        if sections is None:
            sections, model, kind = draft_sections(board), "draft-v1", "draft"
            extra = {"fallback_reason": reason}
        else:
            kind, extra = "generated", {"fallback_from": fallback_from} if fallback_from else {}
        markdown = assemble(board, {k: clean_body(v, board, TITLE[k]) for k, v in sections.items()})
    markdown = with_reference_map(markdown, board)
    save_version(db, user_id, board_id, markdown, kind, {
        **extra, **({"job_id": job_id} if job_id else {}), **({"cluster_id": scope} if scope else {}), "model": model, "cluster_ids": params.get("cluster_ids") or [],
        "cited": sorted({board.long[s] for s in CITE.findall(markdown) if s in board.long}),
        **({"provider": route.provider} if route else {}),
    })


def _with_fallback(settings: Settings, call):
    """The fine-tuned HF model (when routed there), then the current provider's main model, then its
    cheaper one (separate quota). Returns (result, model, reason, fallback_from): result is None when
    every model failed, with a short reason the page can show; fallback_from is "hf" when the
    fine-tuned model was tried and failed (saved with the version and counted in metrics)."""
    chain = spec_routes(settings)
    if not chain:
        return None, None, "no AI model is configured", None
    tried = []
    fallback_from = None
    for route in chain:
        try:
            return call(route), route.model, None, fallback_from
        except Exception as err:  # noqa: BLE001 - quota/outage: try the next model
            tried.append(str(err))
            log.warning("spec generation with %s (%s) failed: %s", route.model, route.provider, str(err)[:300])
            if route.provider == "hf":
                fallback_from = "hf"
                metrics.fallback("spec", "hf", str(err))
    log.warning("all models failed: %s", [t[:160] for t in tried])
    return None, None, failure_reason(tried), fallback_from


def spec_routes(settings: Settings) -> list[Route]:
    chain = routes(settings, "spec")
    if settings.provider:
        chain.append(Route(settings.provider, routes(settings, "analysis")[0].model))
    return list(dict.fromkeys(chain))


def failure_reason(errors: list[str]) -> str:
    """Provider errors → one line for people: on free tiers the usual cause is a used-up quota."""
    text = " ".join(errors).lower()
    if "per day" in text or "(tpd)" in text or "(rpd)" in text or "quota" in text:
        return "the AI provider's daily limit is used up (it resets within a day)"
    if "429" in text or "rate limit" in text:
        return "the AI provider is rate-limiting requests right now"
    if "413" in text or "too large" in text:
        return "the request was too large for the AI model"
    if "json_validate_failed" in text or "expected schema" in text:
        return "the AI model returned an incomplete answer"
    return "the AI model didn't respond"


# ---------- data ----------

def load_board(db: Supabase, user_id: str, board_id: str, cluster_ids: list[str], scope: str | None = None) -> Board:
    board = db.select("boards", {"id": f"eq.{board_id}", "user_id": f"eq.{user_id}", "select": "id,name"})[0]
    # The secret key skips RLS: every read is limited to the job's user as well as the board.
    mine = {"user_id": f"eq.{user_id}"}
    clusters = db.select("clusters", {"board_id": f"eq.{board_id}", **mine, "select": "id,name,summary,status,source,cluster_members(reference_id,score)"})
    focus = None
    if scope:
        own = next((c for c in clusters if c["id"] == scope), None)
        if not own:
            raise RuntimeError("that cluster no longer exists")
        style = next((s for s in STYLES if s.name.lower() == own["name"].lower()), None)
        focus = Focus(cluster_id=scope, name=own["name"], summary=own.get("summary"), look=style.look if style else None)
        cluster_ids = [scope]
    if cluster_ids:
        chosen = [c for c in clusters if c["id"] in cluster_ids]
    else:
        chosen = [c for c in clusters if c["status"] == "accepted" or c["source"] == "user"] or \
                 [c for c in clusters if c["status"] == "suggested"]
    groups = [(c["name"], [m["reference_id"] for m in sorted(c["cluster_members"], key=lambda m: -m["score"])]) for c in chosen]

    on_board = [i["reference_id"] for i in db.select("board_items", {"board_id": f"eq.{board_id}", **mine, "select": "reference_id"})]
    ids = sorted({r for _, members in groups for r in members}) if cluster_ids else on_board
    if not groups:
        groups = [("Whole board", ids)]
    refs = {r["id"]: r for r in db.select("references", {"id": in_list(ids), **mine, "select": "id,user_id,type,title,source_url,page_url,thumbnail_path,file_path,note,labels"})} if ids else {}
    analyses = {a["reference_id"]: a for a in db.select("analyses", {"reference_id": in_list(ids), **mine, "select": "*"})} if ids else {}
    groups = [(name, [m for m in members if m in refs]) for name, members in groups]
    return Board(id=board_id, name=board["name"], refs=refs, analyses=analyses, short=short_ids(list(refs)), groups=groups, focus=focus)


def short_ids(ids: list[str]) -> dict[str, str]:
    """Shortest unique hex prefix (min 6) per reference, for readable citations."""
    for n in range(6, 13):
        short = {i: i.replace("-", "")[:n] for i in ids}
        if len(set(short.values())) == len(ids):
            return short
    return {i: i.replace("-", "")[:12] for i in ids}


def latest_spec(db: Supabase, board_id: str, cluster_id: str | None = None) -> dict | None:
    """The latest version of the board's design.md, or of one cluster's (`sources.cluster_id`)."""
    rows = db.select("design_specs", {"board_id": f"eq.{board_id}", "sources->>cluster_id": f"eq.{cluster_id}" if cluster_id else "is.null",
                                      "select": "version,markdown", "order": "version.desc", "limit": "1"})
    return rows[0] if rows else None


def save_version(db: Supabase, user_id: str, board_id: str, markdown: str, kind: str, sources: dict) -> int:
    """Version numbers are unique per board (every document on it shares the sequence)."""
    for _ in range(3):  # another writer may take the same version number: retry
        rows = db.select("design_specs", {"board_id": f"eq.{board_id}", "select": "version", "order": "version.desc", "limit": "1"})
        version = (rows[0]["version"] if rows else 0) + 1
        try:
            db.insert("design_specs", {"board_id": board_id, "user_id": user_id, "version": version,
                                       "markdown": markdown, "kind": kind, "sources": sources})
            return version
        except RuntimeError as err:
            if "23505" not in str(err):
                raise
    raise RuntimeError("could not save spec version")


# ---------- aggregation (in code, exact) ----------

def aggregate(board: Board) -> dict:
    """Palette by weighted k-means over every analysed palette, plus frequency counts with citations."""
    colours, weights, owners = [], [], []
    for ref_id, a in board.analyses.items():
        for rank, hex_ in enumerate(a.get("palette") or []):
            colours.append([int(hex_[i:i + 2], 16) for i in (1, 3, 5)])
            weights.append(1 / (rank + 1))
            owners.append(ref_id)
    palette = []
    if colours:
        x = np.array(colours, dtype=float)
        k = min(8, len({tuple(c) for c in colours}))
        model = KMeans(n_clusters=k, n_init=4, random_state=0).fit(x, sample_weight=weights)
        total = sum(weights)
        for label in range(k):
            idx = [i for i, lab in enumerate(model.labels_) if lab == label]
            share = sum(weights[i] for i in idx) / total
            refs = sorted({board.short[owners[i]] for i in idx})
            palette.append({"hex": to_hex(model.cluster_centers_[label]), "share": round(share, 3), "refs": refs})
        palette.sort(key=lambda p: -p["share"])

    def counted(column: str, limit: int = 12):
        counts, where = Counter(), {}
        for ref_id, a in board.analyses.items():
            for value in dict.fromkeys(a.get(column) or []):
                counts[value] += 1
                where.setdefault(value, []).append(board.short[ref_id])
        return [{"value": v, "count": c, "refs": where[v][:6]} for v, c in counts.most_common(limit)]

    agg = {"palette": palette, "fonts": counted("fonts"), "components": counted("components"),
           "effects": counted("effects"), "tags": counted("tags", 15), "mood": counted("mood", 8)}
    if measured := measured_aggregate(board):
        agg["measured"] = measured
    return agg


def measured_of(analysis: dict | None) -> measure.Measured | None:
    """The values measure() stored with a reference's analysis (observed.measured), if any."""
    return measure.parse(((analysis or {}).get("observed") or {}).get("measured"))


def measured_aggregate(board: Board, top: int = 3) -> dict:
    """Code-measured values across the references, by role: the most used colour per role, the
    font per role, radii and spacing base, each with the references it comes from. DOM values
    (read from the live page) rank before pixel ones. Empty when nothing was measured."""
    votes: dict[tuple, dict] = {}

    def vote(group: str, role: str, value: tuple, item: dict, ref_id: str, dom: bool) -> None:
        v = votes.setdefault((group, role, value), {**item, "count": 0, "refs": [], "_dom": 0})
        v["count"] += 1
        v["_dom"] += dom
        if len(v["refs"]) < 6:
            v["refs"].append(board.short[ref_id])

    for ref_id, a in board.analyses.items():
        m = measured_of(a)
        if m is None:
            continue
        dom = m.source == "dom"
        for role, hex_ in m.colors.items():
            vote("colors", role, (hex_,), {"hex": hex_}, ref_id, dom)
        for role, f in m.fonts.items():
            item = {"family": f.family} if f.family else {"similar_to": f.similar_to[:3], "category": f.category}
            item.update({k: v for k, v in (("size", f.size), ("weight", f.weight), ("line_height", f.line_height),
                                           ("letter_spacing", f.letter_spacing or None)) if v is not None})
            item["units"] = m.units
            vote("fonts", role, tuple(sorted((k, str(v)) for k, v in item.items())), item, ref_id, dom)
        for kind, px in m.radii.items():
            vote("radii", kind, (px,), {"px": px}, ref_id, dom)
        if m.spacing_base:
            vote("spacing", "base", (m.spacing_base,), {"px": m.spacing_base}, ref_id, dom)
        if m.spacing:
            vote("spacing", "scale", tuple(m.spacing.values()), {"px": list(m.spacing.values())}, ref_id, dom)

    out: dict[str, dict[str, list]] = {}
    for (group, role, _), v in sorted(votes.items(), key=lambda kv: (-kv[1]["_dom"], -kv[1]["count"])):
        entries = out.setdefault(group, {}).setdefault(role, [])
        if len(entries) < top:
            entries.append({k: val for k, val in v.items() if k != "_dom"} | {"from": "dom" if v["_dom"] else "pixels"})
    return out


def reference_lines(board: Board, ids: list[str] | None = None, budget: int | None = None) -> str:
    """One line per reference, best-scoring cluster members first. With a character budget,
    stops when it's used up; the aggregates still cover every reference."""
    ordered = ids or list(dict.fromkeys([r for _, members in board.groups for r in members] + list(board.refs)))
    ordered = with_visual_variety(board, ordered)
    lines: list[str] = []
    used = 0
    for n, ref_id in enumerate(ordered):
        line = _reference_line(board, ref_id)
        if budget is not None and budget >= 800 and len(ordered) > 1 and n < 2:
            line = line[:budget // 2 - 1]
        if budget is not None and used + len(line) > budget and lines:
            lines.append(f"(+{len(ordered) - n} more references not listed; their colours, fonts and components are in the aggregates)")
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def with_visual_variety(board: Board, ordered: list[str]) -> list[str]:
    """Give a saved image and a page/screenshot an early slot when both are available."""
    if not ordered:
        return ordered
    first = ordered[0]
    image_first = board.refs[first]["type"] == "image"
    other = next((r for r in ordered[1:] if (board.refs[r]["type"] == "image") != image_first), None)
    return [first, other, *(r for r in ordered[1:] if r != other)] if other else ordered


def _reference_line(board: Board, ref_id: str) -> str:
    r, a = board.refs[ref_id], board.analyses.get(ref_id) or {}
    obs, inf = a.get("observed") or {}, a.get("inferred") or {}
    # Titles, notes and labels come from web pages and the user: quoted on one line (see `untrusted`).
    parts = [f"[ref:{board.short[ref_id]}] {r['type']}: \"{untrusted(r.get('title') or 'untitled', 160)}\""]
    styles = [s.get("name") for s in inf.get("styles") or [] if isinstance(s, dict)]
    for label, value in [("user note", r.get("note")), ("caption", a.get("caption")),
                         ("imagery (observed)", obs.get("imagery")), ("typography (observed)", obs.get("typography")),
                         ("design style", styles), ("summary", a.get("summary")), ("tags", a.get("tags")),
                         ("measured (exact)", measure.summary(measured_of(a))), ("palette", a.get("palette")),
                         ("layout (observed)", obs.get("layout")),
                         ("components", a.get("components")), ("effects", a.get("effects")),
                         ("fonts (inferred)", inf.get("font_guesses")), ("motion (inferred)", inf.get("motion_hints")),
                         ("labels", r.get("labels"))]:
        if value:
            limit = 350 if label == "measured (exact)" else 180
            parts.append(f"{label}: {untrusted(', '.join(map(str, value)) if isinstance(value, list) else value, limit)}")
    return " · ".join(parts)[:1300]


# ---------- LLM steps ----------

def generate_sections(settings: Settings, db: Supabase, board: Board, route: Route,
                      progress: Progress | None = None) -> dict[str, str]:
    agg = aggregate(board)
    if route.provider == "groq":
        return generate_in_batches(settings, board, agg, route, progress)
    budget = prompt_budget(settings, route.provider)
    briefs = ""
    if len(board.groups) > 1:  # map: one brief per cluster
        out = []
        for name, members in board.groups:
            brief = structured(settings, "spec", SYSTEM, f"Cluster “{name}” on board “{board.name}”.\n\nReferences:\n"
                               f"{reference_lines(board, members, budget)}\n\nWrite the brief.", ClusterBrief, route=route)
            out.append(f"### {name}\n" + "\n".join(f"- {k}: {v}" for k, v in brief.model_dump().items()))
        briefs = "Cluster briefs:\n" + "\n\n".join(out) + "\n\n"
    pictures = load_images(db, board) if route.provider != "hf" or settings.hf_images else []
    image_context = ""
    if pictures:
        image_refs = ", ".join(f"[ref:{board.short[r]}]" for r, _ in pictures)
        image_context = f"Attached images in order: {image_refs}.\n"
    prompt = (
        f"{board.focus_line()}Board: “{board.name}” — {len(board.refs)} references in {len(board.groups)} group(s): "
        f"{', '.join(n for n, _ in board.groups)}.\n\n"
        f"Measured aggregates (exact, from pixels and analyses):\n{json.dumps(agg, separators=(',', ':'))}\n\n{briefs}"
        f"References:\n{reference_lines(board, budget=budget)}\n\n"
        f"{image_context}Write every section of design.md."
    )
    on_text = (lambda raw: progress(partial_document(board, partial_fields(raw, list(TITLE))))) if progress else None
    result = structured(settings, "spec", SYSTEM, prompt, SpecSections,
                        images=[image for _, image in pictures], route=route, on_text=on_text)
    return result.model_dump()


def partial_document(board: Board, sections: dict[str, str]) -> str:
    """What the page shows while the document is written: the sections so far, cleaned like the final ones."""
    return assemble(board, {k: clean_body(v, board, TITLE[k]) for k, v in sections.items()})


def partial_fields(raw: str, keys: list[str]) -> dict[str, str]:
    """The string fields of a JSON object that is still being streamed: each key's value so far
    (an unfinished string is cut at its last complete character). Keys not reached yet are left out."""
    text = THINK.sub("", raw)
    out: dict[str, str] = {}
    for key in keys:
        start = re.search(r'"%s"\s*:\s*"' % re.escape(key), text)
        if not start:
            continue
        i = end = start.end()
        escaped = False
        while end < len(text):
            ch = text[end]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                break
            end += 1
        segment = text[i:end - 1 if escaped else end]  # a lone trailing backslash: its escape hasn't arrived
        segment = re.sub(r"\\u[0-9a-fA-F]{0,3}$", "", segment)  # nor has all of a \uXXXX
        try:
            out[key] = json.loads(f'"{segment}"')
        except ValueError:
            continue
    return out


def generate_in_batches(settings: Settings, board: Board, agg: dict, route: Route,
                        progress: Progress | None = None) -> dict[str, str]:
    """The whole document in SECTION_BATCHES calls, each prompt trimmed to fit one request."""
    head = board_header(board, agg)
    out: dict[str, str] = {}
    for n, (keys, out_tokens) in enumerate(SECTION_BATCHES, 1):
        earlier = "".join(f"\n## {TITLE[k]} (already written: stay consistent)\n{out[k][:700]}\n" for k in CARRY if k in out)
        ask = (f"\nWrite these sections of design.md: {', '.join(TITLE[k] for k in keys)}. "
               "Use only the space needed for the decisions, up to about 250 words per section. "
               "Use tables when comparing roles and lists when specifying actions. Cite every bullet and table row.")
        room = _room(out_tokens, head, earlier, ask)
        prompt = f"{head}\nReferences:\n{reference_lines(board, budget=room)}\n{earlier}{ask}"
        schema = _section_model(keys, f"DesignSpecPart{n}")
        out.update(_twice(lambda: structured(settings, "spec", SYSTEM, prompt, schema, route=route, max_tokens=out_tokens)).model_dump())
        if progress and n < len(SECTION_BATCHES):  # Groq doesn't stream structured output: a batch at a time
            progress(partial_document(board, out))
    return out


def _twice(call):
    """Strict JSON output now and then comes back incomplete (a section missing): one more try
    usually works, and is much cheaper than falling back to a draft."""
    try:
        return call()
    except Exception as err:  # noqa: BLE001 - only schema misses are retried
        if "json_validate_failed" not in str(err) and "does not match the expected schema" not in str(err):
            raise
        log.warning("structured output incomplete, retrying once: %s", str(err)[:200])
        return call()


def board_header(board: Board, agg: dict) -> str:
    groups = "; ".join(f"“{name}” ({len(members)}): {' '.join(f'[ref:{board.short[r]}]' for r in members[:8])}"
                       for name, members in board.groups)
    return (f"{board.focus_line()}Board: “{board.name}” — {len(board.refs)} references. Style families: {groups}.\n\n"
            f"Measured aggregates (exact, from pixels and analyses):\n{json.dumps(agg, separators=(',', ':'))}\n")


def _room(out_tokens: int, *fixed: str) -> int:
    """Characters of reference lines that still fit in one Groq request beside the fixed text."""
    used = (len(SYSTEM) + sum(len(f) for f in fixed)) / CHARS_PER_TOKEN + out_tokens + 400  # + schema
    return max(1200, int((GROQ_REQUEST_TOKENS - used) * CHARS_PER_TOKEN))


def regenerate_section(settings: Settings, board: Board, current_markdown: str, section: str, route: Route,
                       progress: Progress | None = None) -> str:
    key, title, hint = next(s for s in SECTIONS if s[0] == section)
    agg = json.dumps(aggregate(board), separators=(',', ':'))
    ask = f"Rewrite only the section “{title}”. {hint}"
    if route.provider == "groq":
        # One request: the current document and the references share what's left after the answer.
        out_tokens = 2600
        doc_budget = max(2000, _room(out_tokens, agg, ask) // 2)
        current = current_markdown[:doc_budget]
        refs = reference_lines(board, budget=_room(out_tokens, agg, ask, current))
    else:
        out_tokens, budget = None, prompt_budget(settings, route.provider)  # the current document shares the budget with the references
        current, refs = current_markdown[:budget], reference_lines(board, budget=budget // 2)
    prompt = (
        f"{board.focus_line()}Board: “{board.name}”. Measured aggregates:\n{agg}\n\n"
        f"References:\n{refs}\n\n"
        f"Current design.md (the user may have edited it — stay consistent with it):\n{current}\n\n{ask}"
    )
    on_text = None
    if progress:  # the current document, with this section being rewritten in place
        on_text = lambda raw: progress(replace_section(  # noqa: E731
            current_markdown, title, clean_body(partial_fields(raw, ["markdown"]).get("markdown", ""), board, title)))
    return _twice(lambda: structured(settings, "spec", SYSTEM, prompt, SectionText, route=route, max_tokens=out_tokens,
                                     on_text=on_text)).markdown


def key_images(board: Board) -> list[str]:
    """Round-robin by group, with space for both artwork and interface references."""
    groups = [[r for r in members if board.refs[r].get("thumbnail_path") or board.refs[r].get("file_path")]
              for _, members in board.groups]
    order = [members[depth] for depth in range(MAX_IMAGES) for members in groups if depth < len(members)]
    order += [r for r, ref in board.refs.items() if ref.get("thumbnail_path") or ref.get("file_path")]
    return with_visual_variety(board, list(dict.fromkeys(order)))[:MAX_IMAGES]


def load_images(db: Supabase, board: Board) -> list[tuple[str, Image.Image]]:
    images = []
    for ref_id in key_images(board):
        try:
            ref = board.refs[ref_id]
            owner = ref.get("user_id", "")
            path = owned_path(ref.get("thumbnail_path"), owner) or owned_path(ref.get("file_path"), owner)
            if not path:
                continue
            img = Image.open(io.BytesIO(db.download(path)))
            img.load()
            images.append((ref_id, img))
        except Exception:  # noqa: BLE001 - a missing image just means one fewer key reference
            continue
    return images


# ---------- fallback draft (no LLM) ----------

def draft_sections(board: Board) -> dict[str, str]:
    """Built only from stored analyses: less prose, but every value is real and cited."""
    agg = aggregate(board)
    cite = lambda refs: " ".join(f"[ref:{r}]" for r in refs[:4])  # noqa: E731
    rows = lambda items: "\n".join(f"- {i['value']} ({i['count']}×) {cite(i['refs'])}" for i in items) or "- Not enough data yet."  # noqa: E731
    roles = ["Primary", "Secondary", "Accent", "Background", "Surface", "Muted", "Highlight", "Extra"]
    palette = "| Role | Hex | Share | References |\n|---|---|---|---|\n" + "\n".join(
        f"| {roles[i]} | `{p['hex']}` | {p['share']:.0%} | {cite(p['refs'])} |" for i, p in enumerate(agg["palette"]))
    tokens = "\n".join(f"  --color-{roles[i].lower()}: {p['hex']};" for i, p in enumerate(agg["palette"]))
    fonts = [f["value"] for f in agg["fonts"][:2]] or ["Inter"]
    typography = "**Inferred** font matches from the analyses:\n" + rows(agg["fonts"])
    measured = agg.get("measured") or {}
    if by_role := measured.get("colors"):  # measured roles beat palette order
        palette = "| Role | Hex | Measured from | References |\n|---|---|---|---|\n" + "\n".join(
            f"| {role.replace('_', ' ')} | `{e[0]['hex']}` | {e[0]['from']} | {cite(e[0]['refs'])} |" for role, e in by_role.items())
        tokens = "\n".join(f"  --color-{role.replace('_', '-')}: {e[0]['hex']};" for role, e in by_role.items())
    if by_role := measured.get("fonts"):
        lines = []
        for role, entries in by_role.items():
            f = entries[0]
            looks = ", ".join(f.get("similar_to") or [])
            name = f"`{f['family']}`" if f.get("family") else f"similar to {looks}" if looks else f.get("category") or "unknown"
            size = f" {f['size']:g} {f['units']}" if f.get("size") else ""
            weight = f" / {f['weight']}" if f.get("weight") else ""
            lines.append(f"- {role}: {name}{size}{weight} (**Observed**, from {f['from']}) {cite(f['refs'])}")
        typography = "Measured by code:\n" + "\n".join(lines) + "\n\n" + typography
        named = [e[0]["family"] for r in ("display", "heading", "body") for e in [by_role.get(r)] if e and e[0].get("family")]
        if named:
            fonts = [named[0], named[-1]]
    note = "_Draft built from stored analyses without an AI model; regenerate when a model is available._\n\n"
    layout = "\n".join(f"- {a['layout_notes']} [ref:{board.short[r]}]" for r, a in board.analyses.items() if a.get("layout_notes"))
    imagery = [
        f"- **Observed** {untrusted(detail, 180)} [ref:{board.short[ref_id]}]"
        for ref_id, analysis in board.analyses.items()
        for detail in (analysis.get("observed") or {}).get("imagery") or []
    ]
    return {
        "direction": note + "**Inferred** from analysis tags and mood:\n" + rows(agg["tags"][:8] + agg["mood"][:4]),
        "palette": "**Observed** — measured from pixels across the references.\n\n" + palette,
        "typography": typography,
        "layout": "**Observed** layout notes:\n" + (layout[:3000] or "- Not enough data yet."),
        "imagery": "\n".join(imagery[:12]) or "_No imagery details were recorded in the stored analyses._",
        "components": "**Observed** components:\n" + rows(agg["components"]),
        "effects": "**Observed** effects:\n" + rows(agg["effects"]),
        "motion": "**Inferred**: no motion data in a draft; regenerate with a model.",
        "responsive": "**Inferred**: mobile-first; stack multi-column layouts below 768px.",
        "guardrails": "**Inferred**: keep to the palette and fonts above; no new accent colours or typefaces without a reference.",
        "implementation": f"```css\n:root {{\n{tokens}\n  --font-display: '{fonts[0]}', system-ui, sans-serif;\n"
                          f"  --font-body: '{fonts[-1]}', system-ui, sans-serif;\n}}\n```",
    }


# ---------- markdown assembly ----------

def assemble(board: Board, sections: dict[str, str]) -> str:
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    source = (f"the {len(board.refs)} references of the “{board.focus.name}” cluster on board “{board.name}”" if board.focus
              else f"{len(board.refs)} references ({', '.join(n for n, _ in board.groups)})")
    head = (f"# design.md — {board.title}\n\n> Generated by JustCreate on {date} from {source}. "
            "**Observed** = visible in the references · **Inferred** = estimated. "
            "Citations like [ref:xxxxxx] point to the key references and the reference map.\n")
    body = "\n".join(f"\n## {n}. {title}\n\n{sections.get(key, '').strip()}\n" for n, (key, title, _) in enumerate(SECTIONS, 1))
    return head + body


def split_sections(markdown: str) -> tuple[str, list[tuple[str, str]]]:
    """(preamble, [(title, body)]) by `## n. Title` headings."""
    matches = list(HEADING.finditer(markdown))
    if not matches:
        return markdown, []
    parts = [(m.group(1), markdown[m.end():matches[i + 1].start() if i + 1 < len(matches) else len(markdown)])
             for i, m in enumerate(matches)]
    return markdown[:matches[0].start()], parts


def replace_section(markdown: str, title: str, body: str) -> str:
    preamble, parts = split_sections(markdown)
    if not any(t == title for t, _ in parts):
        parts.append((title, ""))
    return _join(preamble, [(t, f"\n\n{body.strip()}\n" if t == title else b) for t, b in parts])


def md_url(url: str | None) -> str:
    """A link target safe to put in markdown: http(s) only, in <angle brackets> when it has spaces
    or parentheses (which would end a bare link early); "" for anything else."""
    url = (url or "").strip()
    if not re.match(r"https?://", url, re.I) or re.search(r"[<>\x00-\x1f\x7f]", url):
        return ""
    return f"<{url}>" if re.search(r"[ ()]", url) else url


def key_references(board: Board) -> str:
    """The references the document is built from, best first, each with its image: the public file
    when it has one (a saved image's own URL), else `ref:<id>`, which the JustCreate preview shows
    and an agent can fetch with the MCP `get_references` tool. Built in code: every value is real."""
    order = with_visual_variety(board, list(dict.fromkeys(
        [r for _, members in board.groups for r in members] + list(board.refs))))[:MAX_KEY_REFS]
    blocks, stored = [], False
    for ref_id in order:
        r, a = board.refs[ref_id], board.analyses.get(ref_id) or {}
        s = board.short[ref_id]
        title = re.sub(r"[\[\]|]", "", (r.get("title") or "untitled").strip())[:80]
        caption = re.sub(r"[\[\]]", "", (a.get("caption") or "").strip())
        src = md_url(r.get("source_url"))
        public = r["type"] == "image" and PUBLIC_IMAGE.search(src)
        stored = stored or not public
        styles = [x.get("name") for x in (a.get("inferred") or {}).get("styles") or [] if isinstance(x, dict)]
        palette = " ".join(f"`{h}`" for h in (a.get("palette") or [])[:6])
        facts = " · ".join(f for f in [f"**Style:** {', '.join(styles)}" if styles else "",
                                         f"**Palette:** {palette}" if palette else ""] if f)
        link = md_url(r.get("page_url")) or md_url(r.get("source_url"))
        lines = [f"### {s} · {title}", "", f"![{caption[:120] or title}]({src if public else f'ref:{s}'})", ""]
        lines += [f"- {facts}"] if facts else []
        lines += [f"- {caption}"] if caption else []
        lines += [f"- [Source]({link})"] if link else []
        blocks.append("\n".join(lines))
    intro = "The references this design.md is built from, best first."
    if stored:
        intro += " Images marked `ref:` are stored in JustCreate: fetch them with the `get_references` tool."
    more = len(board.refs) - len(order)
    tail = f"\n\n_{more} more in the reference map below._" if more > 0 else ""
    return f"\n\n{intro}\n\n" + "\n\n".join(blocks) + tail + "\n"


def with_reference_map(markdown: str, board: Board) -> str:
    """(Re)builds the two closing sections from the board: key references and the reference map."""
    preamble, parts = split_sections(markdown)
    parts = [(t, b) for t, b in parts if t not in (REF_MAP, KEY_REFS)]
    cited_in: dict[str, list[int]] = {}
    for n, (_, b) in enumerate(parts, 1):
        for s in CITE.findall(b):
            cited_in.setdefault(s, []).append(n)
    rows = []
    for ref_id, r in board.refs.items():
        s = board.short[ref_id]
        link = md_url(r.get("source_url")) or md_url(r.get("page_url"))
        title = re.sub(r"[\[\]]", "", (r.get("title") or "untitled")).replace("|", "/")[:80]
        where = ", ".join(f"§{n}" for n in sorted(set(cited_in.get(s, [])))) or "—"
        rows.append(f"| {s} | {title} | {r['type']} | {where} | {f'[source]({link})' if link else '—'} |")
    table = "\n\n| Ref | Title | Type | Cited in | Source |\n|---|---|---|---|---|\n" + "\n".join(rows) + "\n"
    return _join(preamble, parts + [(KEY_REFS, key_references(board)), (REF_MAP, table)])


def clean_body(text: str, board: Board, title: str | None = None) -> str:
    """Model output for one section: drop a repeated section heading, demote any `#`/`##` headings so
    they can't split the document, drop citations to ids that aren't on this board, and drop active
    HTML (script, iframe, style…) a prompt-injected reference could have talked the model into."""
    text = SHELL_PIPE.sub("", ACTIVE_HTML.sub("", text))
    lead = LEADING_HEADING.match(text)
    if lead:
        level, words = re.match(r"\s*(#+) (?:\d+\.\s*)?(.*)", lead.group(0)).groups()
        if len(level) <= 2 or (title and words.strip().lower() == title.lower()):
            text = text[lead.end():]
    text = TOP_HEADINGS.sub("### ", text)
    text = CITE_GROUP.sub(lambda m: " ".join(f"[ref:{i}]" for i in re.findall(r"[0-9a-f]{6,12}", m.group(1))), text)
    return CITE.sub(lambda m: m.group(0) if m.group(1) in board.long else "", text).strip()


def _join(preamble: str, parts: list[tuple[str, str]]) -> str:
    """One blank line around every heading, however many the bodies carried in."""
    return preamble.rstrip() + "\n" + "".join(f"\n## {n}. {t}\n\n{b.strip()}\n"
                                               for n, (t, b) in enumerate(parts, 1)).rstrip() + "\n"
