"""A DESIGN.md for one saved image: the fine-tuned per-image model (build spec §3.14).

    markdown, model, kind = design.write(settings, image, measured, progress=…)

Input, exactly as in training (training/align.py prompt_for, training/sft_data.py messages): one user
turn with the screenshot, then INSTRUCTION + measure.prompt_block(measured). No system prompt. The
model copies the measured values into the front matter and writes the taste.

Order: the fine-tuned model on the HF endpoint / gateway (LLM_PROVIDER=hf), then the current online
provider's vision model with the same instruction (D4), then a draft built by code from the measured
values alone ("draft"), so a capture always gets a DESIGN.md.
"""

from __future__ import annotations

import logging
from typing import Callable

from PIL import Image
from pydantic import BaseModel, Field

from . import llm, measure
from .config import Settings
from .llm import Route
from .measure import Measured

log = logging.getLogger(__name__)
TASK = "design"
MAX_TOKENS = 4096
WIDTH = 768  # training screenshots are 768 px wide
MAX_SIDE = 1280

# Same words as training/align.py INSTRUCTION (tests/test_design.py checks they stay the same).
INSTRUCTION = (
    "Look at this website screenshot and write its DESIGN.md: YAML front matter with name, website, "
    "design_language, description, colors, typography, rounded and spacing tokens, followed by the sections "
    "Overview, Colors, Typography, Layout, Shapes & Depth, Components and Do's and Don'ts. Put the measured "
    "values below into the front matter exactly as given (colour roles, fonts, rounded and spacing scales); "
    "describe mood, style, layout, hierarchy and design language from the screenshot."
)
FALLBACK_SYSTEM = (
    "You write DESIGN.md files: a design system description of one website screenshot, for coding agents. "
    "Reply with the markdown document in the `markdown` field: YAML front matter between --- lines, then the "
    "sections as ## headings. " + llm.UNTRUSTED_RULE
)


class DesignDoc(BaseModel):
    markdown: str = Field(description="The whole DESIGN.md: YAML front matter, then the sections")


def prompt(measured: Measured | dict | None) -> str:
    block = measure.prompt_block(measured)
    return f"{INSTRUCTION}\n\n{block}" if block else INSTRUCTION


def model_image(image: Image.Image) -> Image.Image:
    """As in training: at most 768 px wide, the longer side capped (tall pages cost vision tokens)."""
    img = image.convert("RGB")
    if img.width > WIDTH:
        img = img.resize((WIDTH, max(1, round(img.height * WIDTH / img.width))), Image.LANCZOS)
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
          context: dict | None = None, progress: Callable[[str], None] | None = None) -> tuple[str, str, str]:
    """(markdown, model, kind): kind "generated" from a model, "draft" from the measured values only."""
    text = prompt(measured)
    picture = model_image(image) if image is not None else None
    for route in routes(settings):
        try:
            if route.provider == "hf":
                out = llm.markdown(settings, TASK, text, picture, max_tokens=MAX_TOKENS, max_side=MAX_SIDE, on_text=progress)
            else:
                extra = _context(context)
                out = llm.structured(settings, TASK, FALLBACK_SYSTEM, f"{text}\n\n{extra}".strip(), DesignDoc,
                                     [picture] if picture is not None else None, route=route).markdown
            return clean(out, measured), route.model, "generated"
        except Exception as err:  # noqa: BLE001 - outage / quota: the next one may manage
            log.warning("DESIGN.md with %s (%s) failed: %s", route.model, route.provider, str(err)[:300])
    return draft(measured, context), "draft-v1", "draft"


def _context(context: dict | None) -> str:
    if not context:
        return ""
    lines = [f"{k.capitalize()}: {llm.untrusted(v, 200)}" for k, v in context.items() if v and k in ("title", "host")]
    return "Page (quoted data):\n" + "\n".join(lines) if lines else ""


def clean(markdown: str, measured: Measured | dict | None) -> str:
    """Scripts, embeds and `curl … | sh` lines out (the document goes to coding agents); a reply
    without front matter gets the measured one."""
    from .spec import ACTIVE_HTML, SHELL_PIPE

    out = SHELL_PIPE.sub("", ACTIVE_HTML.sub("", markdown)).strip()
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
