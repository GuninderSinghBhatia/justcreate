"""The fine-tuned model's input must equal its training data (COLOR_FONT_TOOLS.md §18.4).

fixtures/v3_rows.json: four test rows of guninder07/screenshot-to-design-md-v3 (three DOM-measured,
one css-source), only their prompt, name, website and measured values.
"""

import json
from pathlib import Path

import pytest

from worker import measure, model_prompt

ROWS = json.loads((Path(__file__).parent / "fixtures" / "v3_rows.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("row", ROWS, ids=[r["brand"] for r in ROWS])
def test_prompt_is_the_training_prompt_character_for_character(row):
    assert model_prompt.prompt(json.loads(row["measured"]), row["name"], row["website"]) == row["prompt"]


def test_to_v3_has_the_dataset_shape_units_and_order():
    dom = {"version": 1, "source": "dom", "scope": "page",
           "colors": {"ink": "#252228", "canvas": "#ffffff", "muted": "#858585", "cta": "#252228", "heading": "#111111",
                      "ctaText": "#ffffff", "surface": "#e7e5ff"},
           "fonts": {"body": {"family": "SF Pro Text", "size": 12.3, "weight": 600, "lineHeight": 18, "letterSpacing": 0},
                     "display": {"family": "Aave Repro", "size": 40, "weight": 550, "lineHeight": 48, "letterSpacing": -1.2},
                     "label": {"family": "SF Pro Text", "size": 11, "weight": 500, "lineHeight": None}},
           "elements": {"button": {"family": "Aave Repro", "size": 14, "weight": 450, "lineHeight": 16.8}},
           "radii": {"card": 0, "button": 9999}, "spacing": {"xs": 4, "sm": 5, "md": 8}}
    v3 = model_prompt.to_v3(measure.from_dom(dom), dom)
    assert list(v3) == ["source", "colors", "typography", "rounded", "spacing", "shadows", "contrast"]
    assert v3["colors"] == {"canvas": "#ffffff", "surface": "#e7e5ff", "ink": "#252228", "ink-muted": "#858585", "cta": "#252228"}
    assert list(v3["typography"]) == ["display", "body", "button", "label"]
    assert v3["typography"]["display"] == {"fontFamily": "Aave Repro", "fontSize": "40px", "fontWeight": 550,
                                           "lineHeight": 1.2, "letterSpacing": "-0.03em"}
    assert v3["typography"]["body"]["fontSize"] == "12.3px" and v3["typography"]["body"]["letterSpacing"] == "0"
    assert v3["typography"]["label"]["lineHeight"] == 1.2  # `normal`
    assert v3["rounded"] == {"button": "9999px", "card": "0px"}
    assert v3["spacing"] == {"xs": "4px", "sm": "5px", "md": "8px"}
    assert v3["contrast"] == {"ink/canvas": 15.69, "cta/canvas": 15.69}


def test_pixel_fonts_stay_look_alikes():
    m = measure.Measured(source="pixels", scope="image", units="image px", colors={"canvas": "#000000"},
                         fonts={"display": measure.MeasuredFont(similar_to=["Outfit", "Inter"], category="geometric sans", size=96, weight=700)})
    v3 = model_prompt.to_v3(m)
    assert v3["source"] == "pixels"
    assert v3["typography"]["display"]["fontFamily"] == "similar to Outfit"  # never named as the font


@pytest.mark.parametrize("row", ROWS, ids=[r["brand"] for r in ROWS])
def test_from_v3_reads_dataset_rows_for_scoring(row):
    m = model_prompt.from_v3(row["measured"])
    raw = json.loads(row["measured"])
    assert m is not None and set(m.fonts) == set(raw["typography"])
    if "canvas" in raw["colors"]:
        assert m.colors["canvas"] == raw["colors"]["canvas"].lower()
    for role, t in raw["typography"].items():
        assert m.fonts[role].size == float(t["fontSize"].removesuffix("px"))


@pytest.mark.parametrize("context, expected", [
    ({"title": "Alo Yoga | Women's Yoga Clothes", "url": "https://www.aloyoga.com/collections/x"}, ("Alo Yoga", "https://www.aloyoga.com")),
    ({"title": "Build software faster - Linear", "url": "https://linear.app/"}, ("Linear", "https://linear.app")),
    ({"title": "", "host": "stripe.com"}, ("Stripe", "https://stripe.com")),
    ({}, ("Untitled design", "unknown")),
])
def test_site_name_and_website(context, expected):
    assert model_prompt.site(context) == expected
