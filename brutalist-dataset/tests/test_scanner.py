from pathlib import Path

import pytest

from src.scanner import font_class, radius_px, scan_html, shadow_kind

FIX = Path(__file__).parent / "fixtures" / "scanner"
BRUTAL = ["brutal_raw_html", "brutal_neo", "brutal_mono"]
POLISHED = ["polished_saas", "polished_glass", "polished_tailwind"]


def scan(name):
    return scan_html((FIX / f"{name}.html").read_text(encoding="utf-8"))


# ---------- helpers ----------

def test_shadow_kind():
    assert shadow_kind("8px 8px 0 #000") == "hard"
    assert shadow_kind("4px 4px 0 0 #000") == "hard"
    assert shadow_kind("0 10px 30px rgba(15, 23, 42, 0.08)") == "blur"
    assert shadow_kind("none") is None
    assert shadow_kind("0 0 0 #000") is None


def test_radius_px():
    assert radius_px("0") == 0 and radius_px("4px") == 4
    assert radius_px("9999px") == 9999 and radius_px("50%") == 999
    assert radius_px("1rem") == 16


def test_font_class():
    assert font_class('"Courier New", monospace') == "mono"
    assert font_class("Georgia, serif") == "serif"
    assert font_class("Arial, Helvetica, sans-serif") == "system"
    assert font_class('"Inter", sans-serif') == "webfont"


# ---------- known pages ----------

@pytest.mark.parametrize("name", BRUTAL)
def test_brutalist_pages_score_high_with_no_tells(name):
    r = scan(name)
    assert r["brutalism_score"] >= 70, (name, r)
    assert r["soft_ui_tells"] == [], (name, r["soft_ui_tells"])


@pytest.mark.parametrize("name", POLISHED)
def test_polished_pages_score_low_with_tells(name):
    r = scan(name)
    assert r["brutalism_score"] <= 35, (name, r)
    assert len(r["soft_ui_tells"]) >= 2, (name, r["soft_ui_tells"])


def test_every_brutalist_page_beats_every_polished_page():
    assert min(scan(n)["brutalism_score"] for n in BRUTAL) > max(scan(n)["brutalism_score"] for n in POLISHED) + 30


def test_feature_counts_neo_brutalist():
    f = scan("brutal_neo")["features"]
    assert f["hard_shadows"] == 2 and f["blur_shadows"] == 0
    assert f["hard_borders"] >= 4 and f["thick_borders"] >= 3
    assert f["huge_type"] == 1 and f["grid"] == 1 and f["uppercase"] == 1
    assert f["fonts"]["system"] == 1 and f["gradients"] == 0 and f["flat_palette"]


def test_feature_counts_raw_html():
    f = scan("brutal_raw_html")["features"]
    assert f["no_css"] and f["default_link_style"] and f["table_layout"] == 1
    assert f["retro_tags"] >= 3 and f["unstyled_buttons"] == 2


def test_tells_saas():
    tells = " | ".join(scan("polished_saas")["soft_ui_tells"])
    for t in ("gradient x2", "blur shadow", "rounded-xl card with soft shadow", "pill badge x1", "large border-radius"):
        assert t in tells, (t, tells)


def test_tells_glass_and_avatar_is_not_a_pill():
    r = scan("polished_glass")
    f = r["features"]
    assert f["glass_blur"] == 1 and f["gradients"] == 1 and f["pill_badges"] == 1  # .pill yes, .avatar no


def test_tells_tailwind_classes():
    f = scan("polished_tailwind")["features"]
    assert f["soft_utility_classes"] >= 8
    assert f["rounded_xl_cards"] == 4 and f["gradients"] >= 1 and f["glass_blur"] == 1 and f["pill_badges"] == 1


def test_custom_property_tokens_are_not_counted():
    html = "<style>:root { --wp--preset--gradient--vivid: linear-gradient(135deg, #f00, #00f); --shadow: 0 10px 30px #000; } body { border: 2px solid #000; }</style><p>x</p>"
    r = scan_html(html)
    assert r["features"]["gradients"] == 0 and r["features"]["blur_shadows"] == 0 and r["soft_ui_tells"] == []


@pytest.mark.parametrize("value,count", [
    ("repeating-linear-gradient(45deg,#aaa 0 12px,#bbb 12px 24px)", 0),
    ("linear-gradient(to right,red,red 50%,blue 50%,blue)", 0),
    ("repeating-linear-gradient(rgb(1,2,3) 0 2px,red 3px 4px)", 1),
    ("linear-gradient(red,blue),radial-gradient(circle,black,white)", 2),
])
def test_gradient_stops(value, count):
    html = "<style>body{background:" + value + "}</style>"
    assert scan_html(html)["features"]["gradients"] == count
