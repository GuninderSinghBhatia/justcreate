"""design.repair / design.clean: the fine-tuned model's two format slips (Phase 15 eval) are fixed
before a DESIGN.md is stored; values are left exactly as written."""

from __future__ import annotations

import yaml

from worker import design

GOOD = """---
name: Acme
website: https://acme.dev
description: >-
  A calm editorial site
  with a warm canvas.
colors:
  canvas: '#fafaf7'
  ink: '#111111'
---

## Overview

Text.
"""


def _fm(md: str) -> dict:
    return yaml.safe_load(md.split("---\n", 2)[1])


def test_unindented_quoted_block_scalar_is_indented():
    broken = GOOD.replace("  A calm editorial site\n  with a warm canvas.", "> A calm editorial site\nwith a warm canvas.")
    fm = _fm(design.clean(broken, None))
    assert fm["description"] == "A calm editorial site with a warm canvas."
    assert fm["colors"] == {"canvas": "#fafaf7", "ink": "#111111"}


def test_fenced_reply_without_delimiters_gets_them():
    body = GOOD.replace("---\n", "")
    out = design.clean("```markdown\n" + body + "```\n", None)
    assert out.startswith("---\nname: Acme") and "```" not in out
    assert _fm(out)["website"] == "https://acme.dev" and "## Overview" in out


def test_good_and_prose_only_replies_are_unchanged():
    assert design.repair(GOOD) == GOOD
    assert design.clean(GOOD, None) == GOOD
    assert design.repair("## Overview\n\nJust prose.") == "## Overview\n\nJust prose."


def test_block_scalar_lines_less_indented_than_the_first_are_reindented():
    # fal at repetition_penalty 1.10: first line at 2 spaces, the rest at 1 (YAML ends the scalar there)
    broken = GOOD.replace("  A calm editorial site\n  with a warm canvas.", "  A calm editorial site\n with a warm canvas.")
    fm = _fm(design.clean(broken, None))
    assert fm["description"] == "A calm editorial site with a warm canvas."
    assert fm["colors"]["canvas"] == "#fafaf7"


def test_front_matter_without_closing_delimiter_is_closed_before_the_first_heading():
    # reflect at 1.10: `> `-quoted description, prose lines that look like keys, no closing `---`
    broken = ("---\nname: Reflect\nwebsite: https://reflect.app\ndescription: >-\n"
              "> A note-taking app on a near-black canvas (`#030014`).\n"
              "Colors: `#030014` (canvas), `#e59cff` (accent).\n"
              "Rounded: 12px for cards.\n"
              "## Overview\n\nText.\n")
    out = design.clean(broken, None)
    fm = _fm(out)
    assert fm["name"] == "Reflect" and fm["website"] == "https://reflect.app"
    assert fm["description"] == ("A note-taking app on a near-black canvas (`#030014`). "
                                 "Colors: `#030014` (canvas), `#e59cff` (accent). Rounded: 12px for cards.")
    assert out.split("---\n", 2)[2].startswith("## Overview")
