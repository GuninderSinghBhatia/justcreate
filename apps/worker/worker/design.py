"""A DESIGN.md for one saved image: the fine-tuned per-image model (build spec §3.14).

    written = design.write(settings, image, measured, context=…, progress=…)
    written.markdown, written.model, written.kind, written.fallback_from

Input, exactly as the v3 model was trained (worker/model_prompt.py, COLOR_FONT_TOOLS.md §18.4): one
user turn with the screenshot (top of the page, longest side 768 px), then the v3 prompt with the
measured values. No system prompt, thinking off. The model copies the measured values into the front
matter and writes the taste.

Order: the fine-tuned model on the HF endpoint / gateway (LLM_PROVIDER=hf), then the current online
provider's vision model with the same prompt (D4), then a draft built by code from the measured
values alone ("draft"), so a capture always gets a DESIGN.md. When the fine-tuned model was tried and
another model wrote the document, `fallback_from` says so (stored with the document, counted in
metrics) so we can see how often it happens.
"""

from __future__ import annotations

import logging
import re
from typing import Callable, NamedTuple

from PIL import Image
from pydantic import BaseModel, Field

from . import llm, measure, metrics, model_prompt
from .config import Settings
from .llm import Route
from .measure import Measured

log = logging.getLogger(__name__)
TASK = "design"
MAX_SIDE = 768  # training (and its eval) capped the screenshot's longest side at 768 px
PAGE_RATIO = 2000 / 1024  # training screenshots: the top 2000 px of a page 1024 px wide
FALLBACK_SYSTEM = (
    "You write DESIGN.md files: a design system description of one website screenshot, for coding agents. "
    "Reply with the markdown document in the `markdown` field: YAML front matter between --- lines, then the "
    "sections as ## headings. " + llm.UNTRUSTED_RULE
)
SELECTED_SYSTEM = (
    "You write a design brief from one visual reference. Describe the focal point and the specific choices in "
    "composition, typography and imagery that create its character. For a standalone artwork, describe the medium "
    "and technique. Every recommendation needs a visible cue. Keep the requested YAML and section format, "
    "and return the document in the markdown field. " + llm.UNTRUSTED_RULE
)


class DesignDoc(BaseModel):
    markdown: str = Field(description="The whole DESIGN.md: YAML front matter, then the sections")


class Written(NamedTuple):
    markdown: str
    model: str
    kind: str  # "generated" | "draft"
    fallback_from: str | None = None  # "hf" when the fine-tuned model failed and another model wrote it


def prompt(measured: Measured | dict | None, context: dict | None = None) -> str:
    """The v3 training prompt: site name + website from the page, the measured values in the dataset's shape."""
    name, website = model_prompt.site(context)
    return model_prompt.prompt(model_prompt.to_v3(measured, (context or {}).get("dom")), name, website)


def model_image(image: Image.Image) -> Image.Image:
    """As in training: the top of a tall page (1024:2000 at most), longest side 768 px."""
    img = image.convert("RGB")
    if img.height > img.width * PAGE_RATIO:
        img = img.crop((0, 0, img.width, round(img.width * PAGE_RATIO)))
    if max(img.size) > MAX_SIDE:
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    return img


def routes(settings: Settings) -> list[Route]:
    """The fine-tuned model when routed there, then the online provider's vision model."""
    chain = []
    if settings.provider_for(TASK) == "hf":
        chain.append(Route("hf", settings.hf_model or ""))
    if settings.provider:
        chain.append(llm.routes(settings, "analysis")[0])
    return chain


def write(settings: Settings, image: Image.Image | None, measured: Measured | dict | None, *,
          context: dict | None = None, progress: Callable[[str], None] | None = None,
          route: Route | None = None) -> Written:
    """kind "generated" from a model, "draft" from the measured values only."""
    text = prompt(measured, context)
    picture = model_image(image) if image is not None else None
    if route:
        prompt_text = f"{text}\n\n{_context(context)}".strip()
        on_text = None
        if progress:
            from .spec import partial_fields

            def on_text(raw: str) -> None:
                if partial := partial_fields(raw, ["markdown"]).get("markdown"):
                    progress(partial)

        out = llm.structured(settings, TASK, SELECTED_SYSTEM, prompt_text, DesignDoc,
                             [picture] if picture is not None else None, route=route, on_text=on_text).markdown
        return Written(clean(out, measured), route.model, "generated")
    failed: str | None = None
    for route in routes(settings):
        try:
            if route.provider == "hf":
                out = llm.markdown(settings, TASK, text, picture, max_tokens=settings.hf_max_tokens,
                                   max_side=MAX_SIDE, on_text=progress)
            else:
                extra = _context(context)
                out = llm.structured(settings, TASK, FALLBACK_SYSTEM, f"{text}\n\n{extra}".strip(), DesignDoc,
                                     [picture] if picture is not None else None, route=route).markdown
            return Written(clean(out, measured), route.model, "generated", failed)
        except Exception as err:  # noqa: BLE001 - outage / quota / cut off: the next one may manage
            log.warning("DESIGN.md with %s (%s) failed: %s", route.model, route.provider, str(err)[:300])
            if route.provider == "hf":
                failed = "hf"
                metrics.fallback(TASK, "hf", str(err))
    return Written(draft(measured, context), "draft-v1", "draft", failed)


def _context(context: dict | None) -> str:
    if not context:
        return ""
    lines = [f"{k.capitalize()}: {llm.untrusted(v, 200)}" for k, v in context.items() if v and k in ("title", "host")]
    return "Page (quoted data):\n" + "\n".join(lines) if lines else ""


FENCE_OPEN = re.compile(r"^\s*```[\w-]*[ \t]*\n")
TOP_KEY = re.compile(r"^[A-Za-z_][\w-]*:(\s|$)")
BLOCK_SCALAR = re.compile(r"^([A-Za-z_][\w-]*):\s*[>|][-+]?\s*$")


def repair(md: str) -> str:
    """Fix the two format slips the fine-tuned model makes (Phase 15 eval), nothing else; values are never touched.

    1. The whole answer wrapped in a ```markdown fence, and/or front matter without `---` delimiters
       (base model): the fence goes, `---` goes above the first key and before the first `#` heading.
    2. A block scalar (`description: >-`) whose lines are not indented, sometimes quoted with `> `, or
       indented less than its first line (v3, more often with repetition_penalty 1.10): every line is
       set to 2 spaces under its key up to the next lowercase top-level key.
    3. Front matter opened with `---` but never closed (v3 at 1.10): `---` goes before the first `#` heading.
    """
    text = md.lstrip("﻿")
    if FENCE_OPEN.match(text):
        text = FENCE_OPEN.sub("", text, count=1)
        text = re.sub(r"\n```[ \t]*(\n|$)", r"\n", text, count=1)
    lines = text.strip("\n").split("\n")
    if lines and lines[0].strip() != "---":
        if not TOP_KEY.match(lines[0]):
            return md
        end = next((i for i, ln in enumerate(lines) if ln.startswith("#") or ln.strip() == "---"), len(lines))
        if end < len(lines) and lines[end].strip() == "---":
            lines = ["---"] + lines
        else:
            lines = ["---"] + lines[:end] + ["---"] + lines[end:]
    # A section heading (`## Overview`); `# …` alone could be a YAML comment inside the front matter.
    heading = next((i for i, ln in enumerate(lines) if ln.startswith("##")), len(lines))
    close = next((i for i, ln in enumerate(lines[1:heading], 1) if ln.strip() == "---"), None)
    if close is None:
        if heading == len(lines):
            return md
        lines = lines[:heading] + ["---"] + lines[heading:]  # never closed: close it before the first heading
        close = heading
    fm, out, in_block = lines[1:close], [], False
    for ln in fm:
        # Front-matter keys are lowercase; inside a block scalar, prose such as "Colors: `#030014` …" stays prose.
        if TOP_KEY.match(ln) and not (in_block and not ln[0].islower()):
            in_block = bool(BLOCK_SCALAR.match(ln))
            out.append(ln)
        elif in_block and ln.strip():
            # Each line at 2 spaces: unindented, `> `-quoted or less indented than the first all end the scalar.
            out.append("  " + re.sub(r"^>\s?", "", ln.lstrip()))
        else:
            out.append(ln)
    fixed = "\n".join(["---", *out, "---", *lines[close + 1:]]) + "\n"
    return md if fixed.strip() == md.lstrip("﻿").strip() else fixed


def clean(markdown: str, measured: Measured | dict | None) -> str:
    """Format slips repaired (`repair`), scripts, embeds and `curl … | sh` lines out (the document goes to
    coding agents); a reply without front matter gets the measured one."""
    from .spec import ACTIVE_HTML, SHELL_PIPE

    out = SHELL_PIPE.sub("", ACTIVE_HTML.sub("", repair(markdown))).strip()
    if not out.startswith("---"):
        out = front_matter(measured, None) + "\n" + out
    return out + "\n"


def front_matter(measured: Measured | dict | None, context: dict | None) -> str:
    """YAML front matter from the measured values only (the canonical shape training targets use)."""
    m = measure.parse(measured.model_dump() if isinstance(measured, Measured) else measured)
    title = (context or {}).get("title")
    host = (context or {}).get("host")
    lines = ["---", f"name: {_yaml(title or host or 'Saved reference')}"]
    if host:
        lines.append(f"website: {_yaml(host)}")
    if m and m.colors:
        lines.append("colors:")
        lines += [f"  {role}: \"{hex_}\"" for role, hex_ in m.colors.items()]
    if m and m.fonts:
        lines.append("typography:")
        for role, f in m.fonts.items():
            lines.append(f"  {role}:")
            if f.family:
                lines.append(f"    fontFamily: {_yaml(f.family)}")
            else:
                if f.category:
                    lines.append(f"    category: {_yaml(f.category)}")
                if f.similar_to:
                    lines.append(f"    similarTo: [{', '.join(_yaml(s) for s in f.similar_to[:3])}]")
            unit = "px"
            if f.size:
                lines.append(f"    fontSize: {_num(f.size)}{unit}")
            if f.weight:
                lines.append(f"    fontWeight: {f.weight}")
            if f.line_height:
                lines.append(f"    lineHeight: {_num(f.line_height)}{unit}")
            if f.letter_spacing:
                lines.append(f"    letterSpacing: {_num(f.letter_spacing)}{unit}")
    for name, scale in (("rounded", m.rounded if m else {}), ("spacing", m.spacing if m else {})):
        if scale:
            lines.append(f"{name}:")
            lines += [f"  {k}: {_num(v)}px" for k, v in scale.items()]
    lines.append("---")
    return "\n".join(lines) + "\n"


def draft(measured: Measured | dict | None, context: dict | None = None) -> str:
    """No model answered: the measured values, written out. Every value is real; no taste."""
    m = measure.parse(measured.model_dump() if isinstance(measured, Measured) else measured)
    out = [front_matter(m, context), "## Overview", "",
           "Draft from measured values only (no AI model answered). Generate again once a model is set up "
           "for mood, layout and the Do's and Don'ts.", ""]
    if m and m.colors:
        out += ["## Colors", "", "| Role | Hex |", "|---|---|", *(f"| {r} | `{h}` |" for r, h in m.colors.items()), ""]
        if m.contrast:
            out += [f"- Contrast {pair}: {ratio:.2f}:1" for pair, ratio in m.contrast.items()] + [""]
    if m and m.fonts:
        out += ["## Typography", ""]
        for role, f in m.fonts.items():
            name = f.family or (f"similar to {', '.join(f.similar_to[:3])}" if f.similar_to else f.category or "unknown")
            size = f" {_num(f.size)}px" if f.size else ""
            weight = f" / {f.weight}" if f.weight else ""
            out.append(f"- **{role}**: {name}{size}{weight}")
        out.append("")
    if m and (m.rounded or m.spacing):
        out += ["## Shapes & Depth", ""]
        if m.rounded:
            out.append("- Radii: " + ", ".join(f"{k} {_num(v)}px" for k, v in m.rounded.items()))
        if m.spacing:
            out.append("- Spacing: " + ", ".join(f"{k} {_num(v)}px" for k, v in m.spacing.items()))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def _yaml(value: str) -> str:
    """A one-line YAML scalar: quoted, so page titles can't break the front matter."""
    text = " ".join(str(value).split())[:120].replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'
