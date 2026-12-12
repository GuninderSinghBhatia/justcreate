"""Dataset rebuild (Phase 14): target alignment, value fidelity and the builder, on small fixtures.

    cd apps/worker && uv run --group dataset pytest ../../training/tests
"""

from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import align  # noqa: E402
import build_dataset  # noqa: E402
from worker.measure import from_dom, prompt_block  # noqa: E402

SHADCN = """---
name: Acme
website: "https://acme.test"
design_language: editorial
description: >-
  Acme runs navy ink ("#0a1f44") on white, with a blue CTA ("#0066FF") and an old teal (#11aa99). Display type is
  Acme Sans at 48px; body is Acme Text.
colors:
  brand-cta: "#0066ff"
  ink: "#0a1f44"
  canvas: "#ffffff"
  surface-soft: "#f4f5f7"
  ramp-teal: "#11aa99"
  short: "#fff"
typography:
  display-lg:
    fontFamily: "Acme Sans, -apple-system, sans-serif"
    fontSize: 48px
    fontWeight: 500
  body-md:
    fontFamily: "'Acme Text', sans-serif"
    fontSize: 16px
    fontWeight: 400
  code:
    fontFamily: "ui-monospace, monospace"
    fontSize: 13px
rounded:
  sm: "4px"
spacing:
  md: "16px"
---

## Overview

Navy `#0a1f44` text on `#FFFFFF`, CTA in #0066ff. Headlines in Acme Sans; Acme Sansation is something else.

## Colors

- Teal `#11aa99` decorates illustrations.
"""

WEBDESIGNHOT = """---
name: Shop
website: https://shop.test/
design_language: unlabeled
description: "Green actions (#00aa6c) on white."
colors:
  bg: '#ffffff'
  text: '#17202a'
  brand: '#00aa6c'
  nested:
    hover: '#009960'
typography:
  display:
    family: 'Inter, system-ui, sans-serif'
    weights: [600, 700]
  body:
    family: 'Inter, system-ui, sans-serif'
    weights: [400]
  scale:
    h1: { size: 40, weight: 700 }
spacing:
  base: 4
  scale: [0, 4, 8]
---

## Overview

Body in Inter, actions in `#00aa6c`.
"""


def dom(**over) -> dict:
    """A DomMeasured v1 as the extension sends it."""
    base = {
        "version": 1, "source": "dom", "scope": "page", "viewport": {"width": 1280, "height": 800},
        "colors": {"canvas": "#ffffff", "ink": "#0a1f44", "cta": "#0065ff", "ctaText": "#ffffff", "surface": "#f4f5f7"},
        "palette": [{"hex": "#ffffff", "share": 0.8, "as": ["background"]}, {"hex": "#0a1f44", "share": 0.1, "as": ["text"]},
                    {"hex": "#f4f5f7", "share": 0.05, "as": ["background"]}, {"hex": "#0065ff", "share": 0.01, "as": ["background"]}],
        "cssVariables": {"--brand": "#0065ff", "--overlay": "#0a1f4480"},
        "fonts": {
            "display": {"family": "Acme Display", "stack": ["Acme Display"], "source": "webfont", "size": 56, "weight": 600, "lineHeight": 64, "letterSpacing": -1.12},
            "body": {"family": "Acme Text", "stack": ["Acme Text"], "source": "webfont", "size": 16, "weight": 400, "lineHeight": 24, "letterSpacing": 0},
            "mono": {"family": "Consolas", "stack": ["ui-monospace", "Consolas"], "source": "local", "size": 13, "weight": 400, "lineHeight": None, "letterSpacing": 0},
        },
        "elements": {}, "typeScale": [56, 16, 13],
        "rounded": {"sm": 6, "lg": 16, "full": 9999}, "radii": {"button": 6, "card": 16},
        "spacing": {"sm": 8, "md": 16, "lg": 32}, "spacingBase": 8,
        "contrast": {"inkOnCanvas": 16.2}, "confidence": {"colors": 1, "fonts": 1, "shape": 1},
    }
    base.update(over)
    return base


# ---------- parsing ----------

def test_split_and_target_values_from_both_source_formats():
    fm, body = align.split(SHADCN)
    assert fm["name"] == "Acme" and body.lstrip().startswith("## Overview")
    colors = dict(align.target_colors(fm))
    assert colors["brand-cta"] == "#0066ff" and colors["short"] == "#ffffff"  # 3-digit expanded
    assert align.target_families(fm) == {"display": "Acme Sans", "body": "Acme Text"}  # generic-only mono skipped

    fm2, _ = align.split(WEBDESIGNHOT)
    assert dict(align.target_colors(fm2))["nested-hover"] == "#009960"  # nested colours flattened
    assert align.target_families(fm2) == {"display": "Inter", "body": "Inter"}


def test_split_rejects_missing_or_broken_front_matter():
    assert align.split("# Just markdown") is None
    assert align.split("---\nname: [unclosed\n---\nbody") is None
    assert align.split("---\n- a list\n---\nbody") is None


# ---------- alignment ----------

def test_aligned_front_matter_carries_measured_values_exactly():
    m = from_dom(dom())
    a = align.align(SHADCN, m)
    fm, body = align.split(a.design_md)
    assert fm["colors"]["canvas"] == "#ffffff" and fm["colors"]["ink"] == "#0a1f44"
    assert fm["colors"]["cta"] == "#0065ff" and fm["colors"]["cta-text"] == "#ffffff"
    # Target tokens seen on the page are kept (snapped), duplicates of roles and unseen colours dropped.
    assert "ramp-teal" not in fm["colors"] and "brand-cta" not in fm["colors"]
    assert set(fm["colors"].values()) <= set(align.measured_colors(m))
    assert fm["typography"]["display"] == {"fontFamily": "Acme Display", "fontSize": "56px", "fontWeight": 600,
                                           "lineHeight": "64px", "letterSpacing": "-1.12px"}
    assert "lineHeight" not in fm["typography"]["mono"]  # normal line height left out
    assert fm["rounded"] == {"sm": "6px", "lg": "16px", "full": "9999px"}
    assert fm["spacing"] == {"sm": "8px", "md": "16px", "lg": "32px"}
    assert align.value_fidelity(a.design_md, m)["overall"] == 1.0


def test_prose_hexes_and_families_snapped_to_the_measurement():
    a = align.align(SHADCN, from_dom(dom()))
    fm, body = align.split(a.design_md)
    assert "#0065ff" in fm["description"] and "#0066FF" not in fm["description"]  # ΔE-close → measured hex
    assert "#11aa99" in body  # not on the page: left as written, and counted
    assert "#ffffff" in body  # case normalised to the measured hex
    assert "Acme Display" in body and "Acme Display at 48px" in fm["description"]
    assert "Acme Sansation" in body  # a longer word starting with the old name is not touched
    s = a.stats
    assert s["family_renames"] == {"Acme Sans": "Acme Display"}  # Acme Text is measured for body: unchanged
    assert s["unmatched_body_hex"] == 2 and s["body_hex_changed"] >= 2
    assert s["role_agreement"] == 1.0  # canvas, ink and cta all known to the target
    assert s["target_colors"] == 5 and s["matched_colors"] == 4


def test_role_agreement_is_low_for_a_redesigned_site():
    redesigned = dom(colors={"canvas": "#111111", "ink": "#bbbbbb", "cta": "#ff3366"},
                     palette=[{"hex": "#111111", "share": 0.9, "as": ["background"]}], cssVariables={})
    a = align.align(SHADCN, from_dom(redesigned))
    assert a.stats["role_agreement"] == 0.0
    assert a.stats["color_agreement"] == 0.0


def test_webdesignhot_target_aligned_too():
    m = from_dom(dom(colors={"canvas": "#ffffff", "ink": "#17202a", "cta": "#00aa6c"},
                     palette=[{"hex": "#ffffff", "share": 0.9, "as": ["background"]}, {"hex": "#009960", "share": 0.01, "as": ["background"]}],
                     fonts={"body": {"family": "Inter Variable", "stack": ["Inter Variable"], "source": "webfont", "size": 16,
                                     "weight": 400, "lineHeight": 24, "letterSpacing": 0}}))
    a = align.align(WEBDESIGNHOT, m, website="https://shop.test/")
    fm, body = align.split(a.design_md)
    assert fm["colors"]["nested-hover"] == "#009960"
    assert "Inter Variable" in body and fm["typography"] == {"body": {"fontFamily": "Inter Variable", "fontSize": "16px",
                                                                       "fontWeight": 400, "lineHeight": "24px", "letterSpacing": "0px"}}
    assert "scale" not in fm["spacing"] and align.value_fidelity(a.design_md, m)["overall"] == 1.0


def test_pixel_measurement_never_names_a_family():
    from worker.measure import Measured, MeasuredFont

    m = Measured(source="pixels", scope="image", units="image px", colors={"canvas": "#ffffff", "ink": "#0a1f44"},
                 fonts={"display": MeasuredFont(similar_to=["Inter", "Roboto"], category="grotesk", size=40, weight=700)})
    a = align.align(SHADCN, m)
    fm, body = align.split(a.design_md)
    assert fm["typography"]["display"] == {"category": "grotesk", "similarTo": ["Inter", "Roboto"], "fontSize": "40px", "fontWeight": 700}
    assert "Headlines in a grotesk similar to Inter;" in body and "Acme Sans;" not in body


def test_unparsable_inputs_give_none():
    assert align.align("no front matter", from_dom(dom())) is None
    assert align.align(SHADCN, {"not": "measured"}) is None


# ---------- value fidelity ----------

def test_value_fidelity_scores_the_original_and_a_wrong_output():
    m = from_dom(dom())
    original = align.value_fidelity(SHADCN, m)
    assert original["front_matter_valid"] and 0 < original["overall"] < 1
    assert original["extra_colors"] == 2  # #11aa99 never measured; #0066ff is close to #0065ff but not it
    wrong = SHADCN.replace('"#0a1f44"', '"#000000"')
    assert align.value_fidelity(wrong, m)["colors"] < original["colors"]
    assert align.value_fidelity("no front matter", m) == {"front_matter_valid": False, "colors": 0.0, "fonts": 0.0,
                                                          "shape": 0.0, "overall": 0.0, "extra_colors": 0}


def test_value_fidelity_reads_fonts_under_other_names():
    m = from_dom(dom(fonts={"display": dom()["fonts"]["display"]}))
    md = align.align(SHADCN, m).design_md.replace("  display:\n", "  hero-xl:\n")
    assert align.value_fidelity(md, m)["fonts"] == 1.0


def test_prompt_uses_the_worker_block():
    m = from_dom(dom())
    p = align.prompt_for(m)
    assert p.startswith(align.INSTRUCTION) and p.endswith(prompt_block(m))


# ---------- builder ----------

def _png(path: Path, color=(255, 255, 255), size=(1280, 1000), text=True) -> None:
    img = Image.new("RGB", size, color)
    if text:
        d = ImageDraw.Draw(img)
        for y in range(40, size[1], 60):
            d.rectangle([40, y, 900, y + 20], fill=(10, 31, 68))
    img.save(path)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    rows = {"train": [("acme", SHADCN), ("redesigned", SHADCN), ("blocked", SHADCN), ("broken", "no front matter")],
            "test": [("shop", WEBDESIGNHOT)]}
    for split, items in rows.items():
        (src / split).mkdir(parents=True)
        with (src / split / "metadata.jsonl").open("w", encoding="utf-8") as f:
            for brand, md in items:
                _png(src / split / f"{brand}.png", size=(768, 600))
                f.write(json.dumps({"file_name": f"{brand}.png", "brand": brand, "website": f"https://{brand}.test",
                                    "source": "shadcn", "design_language": "editorial", "prompt": "old", "design_md": md}) + "\n")
    return src


def _render(root: Path, brand: str, d: dict | None, **info) -> None:
    r = root / brand
    r.mkdir(parents=True)
    (r / "render.json").write_text(json.dumps({"ok": True, "blocked": False, "url": f"https://{brand}.test/",
                                               "rendered_at": "2026-12-12T00:00:00Z", **info}))
    if d is not None:
        (r / "dom.json").write_text(json.dumps(d))
        _png(r / "shot.png")


def test_build_keeps_splits_aligns_and_reports_drops(source: Path, tmp_path: Path):
    render = tmp_path / "render"
    _render(render, "acme", dom())
    _render(render, "redesigned", dom(colors={"canvas": "#111111", "ink": "#eeeeee", "cta": "#ff3366"},
                                      palette=[{"hex": "#111111", "share": 1, "as": ["background"]}], cssVariables={}))
    _render(render, "blocked", None, blocked=True)
    _render(render, "broken", dom())
    _render(render, "shop", dom(colors={"canvas": "#ffffff", "ink": "#17202a", "cta": "#00aa6c"}))
    out = tmp_path / "out"
    args = Namespace(source=str(source), render=str(render), out=str(out), min_role_agreement=0.5,
                     pixels_fallback=False, overwrite=False, push=None)
    assert build_dataset.build(args) == 0

    train = [json.loads(line) for line in (out / "train" / "metadata.jsonl").read_text(encoding="utf-8").splitlines()]
    test = [json.loads(line) for line in (out / "test" / "metadata.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["brand"] for r in train] == ["acme"] and [r["brand"] for r in test] == ["shop"]
    row = train[0]
    assert Image.open(out / "train" / "acme.png").width == build_dataset.WIDTH
    assert row["measure_source"] == "dom" and row["design_md_original"] == SHADCN
    assert row["prompt"] == align.prompt_for(json.loads(row["measured"]))
    assert align.value_fidelity(row["design_md"], json.loads(row["measured"]))["overall"] == 1.0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["rows_out"] == {"train": 1, "test": 1}
    assert report["dropped"] == {"redesigned (role agreement)": 1, "blocked": 1, "target unparsable": 1}
    assert "Website screenshot + Measured JSON" in (out / "README.md").read_text(encoding="utf-8")

    with pytest.raises(SystemExit):  # an existing output is not replaced silently
        build_dataset.build(args)


def test_build_pixels_fallback_measures_the_old_screenshot(source: Path, tmp_path: Path, monkeypatch):
    from worker.measure import Measured

    render = tmp_path / "render"
    _render(render, "blocked", None, blocked=True)
    seen = []

    def fake_measure(image, dom=None, fonts=True):
        seen.append(image.size)
        return Measured(source="pixels", scope="image", units="image px",
                        colors={"canvas": "#ffffff", "ink": "#0a1f44", "cta": "#0066ff"})

    monkeypatch.setattr(build_dataset, "measure", fake_measure)
    out = tmp_path / "out"
    build_dataset.build(Namespace(source=str(source), render=str(render), out=str(out), min_role_agreement=0.5,
                                  pixels_fallback=True, overwrite=False, push=None))
    train = [json.loads(line) for line in (out / "train" / "metadata.jsonl").read_text(encoding="utf-8").splitlines()]
    # Only "blocked" has a render; the others were never rendered and fall back too ("broken" can't be parsed).
    assert [r["brand"] for r in train] == ["acme", "redesigned", "blocked"] and set(seen) == {(768, 600)}
    blocked = train[2]
    assert blocked["measure_source"] == "pixels" and blocked["render_note"] == "blocked"
    assert train[0]["render_note"] == "not rendered"
    assert align.value_fidelity(blocked["design_md"], json.loads(blocked["measured"]))["front_matter_valid"]


def test_blank_screenshots_are_detected(tmp_path: Path):
    _png(tmp_path / "white.png", text=False)
    _png(tmp_path / "page.png")
    assert build_dataset.blank(Image.open(tmp_path / "white.png"))
    assert not build_dataset.blank(Image.open(tmp_path / "page.png"))


def test_sites_list(source: Path, tmp_path: Path):
    n = build_dataset.write_sites(build_dataset.load_rows(source), tmp_path / "sites.json")
    sites = json.loads((tmp_path / "sites.json").read_text())
    assert n == 5 and sites[0] == {"brand": "acme", "website": "https://acme.test"}


def test_generic_measured_family_still_scores_full_fidelity():
    # Sites that set only `system-ui` / `ui-sans-serif` render a generic family: copied as measured.
    generic = {"family": "system-ui", "stack": ["system-ui"], "source": "generic", "size": 16, "weight": 400,
               "lineHeight": 24, "letterSpacing": 0}
    m = from_dom(dom(fonts={"body": generic, "mono": {**generic, "family": "ui-monospace", "size": 13}}))
    a = align.align(SHADCN, m)
    assert align.value_fidelity(a.design_md, m)["fonts"] == 1.0
    assert align.split(a.design_md)[0]["typography"]["body"]["fontFamily"] == "system-ui"
