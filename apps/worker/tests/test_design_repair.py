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
