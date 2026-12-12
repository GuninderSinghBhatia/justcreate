"""Measure tools, input B (plain images): palette roles + contrast, and fonts from pixels."""

from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from worker import font_refs, fonts
from worker.palette import (blend_mask, contrast_ratio, extract_palette, measure_colors_image, sample,
                            srgb_to_lab)

FONTS = Path(__file__).parent / "fixtures" / "fonts"


def font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"{name}.ttf"), size)


def line(name: str, size: int, text: str, ink="#111111", bg="#ffffff") -> np.ndarray:
    f = font(name, size)
    left, top, right, bottom = f.getbbox(text)
    pad = max(4, size // 4)
    img = Image.new("RGB", (right - left + 2 * pad, bottom - top + 2 * pad), bg)
    ImageDraw.Draw(img).text((pad - left, pad - top), text, font=f, fill=ink)
    return np.asarray(img)


def ui_page(bg="#fafaf7", panel="#f0efe9", ink="#111827", body="#374151", cta="#533afd"):
    img = Image.new("RGB", (1200, 800), bg)
    d = ImageDraw.Draw(img)
    d.rectangle((760, 100, 1150, 650), fill=panel)
    d.text((60, 60), "Build faster products", font=font("Inter-400", 56), fill=ink)
    for i in range(12):
        d.text((60, 180 + i * 30), "The quick brown fox jumps over the lazy dog again", font=font("Inter-400", 18), fill=body)
    d.rounded_rectangle((60, 600, 280, 656), 12, fill=cta)
    d.text((90, 615), "Get started", font=font("Inter-400", 20), fill="#ffffff")
    return img


# --- colour maths ----------------------------------------------------------------------------

def test_wcag_contrast_known_values():
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast_ratio("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)  # the classic just-fails-AA grey
    assert contrast_ratio("#ffffff", "#777777") == contrast_ratio("#777777", "#ffffff")


def test_lab_reference_values():
    lab = srgb_to_lab(np.array([[255, 255, 255], [0, 0, 0], [255, 0, 0]]))
    assert lab[0] == pytest.approx([100, 0, 0], abs=0.05)
    assert lab[1] == pytest.approx([0, 0, 0], abs=0.05)
    assert lab[2] == pytest.approx([53.24, 80.09, 67.20], abs=0.05)


# --- palette ---------------------------------------------------------------------------------

def test_sample_is_256px_and_only_real_colours():
    img = Image.new("RGB", (1000, 500), "#ffffff")
    ImageDraw.Draw(img).rectangle((0, 0, 499, 499), fill="#e6285a")
    px = sample(img)
    assert max(px.shape[:2]) == 256
    assert {tuple(c) for c in px.reshape(-1, 3)} == {(255, 255, 255), (230, 40, 90)}  # nearest: no blends


def test_blend_mask_flags_antialiased_text_edges_only():
    px = line("Inter-400", 40, "Hamburgefonstiv")
    mask = blend_mask(px)
    lab = srgb_to_lab(px)
    grey = (lab[..., 0] > 15) & (lab[..., 0] < 85)  # neither paper nor ink: the anti-aliased rim
    assert mask[grey].mean() > 0.6
    assert mask[lab[..., 0] > 99].mean() < 0.02  # paper stays
    assert not mask[:3].any()  # flat margin


def test_palette_has_no_antialiasing_greys():
    img = Image.new("RGB", (400, 200), "#ffffff")
    d = ImageDraw.Draw(img)
    for i in range(6):
        d.text((10, 10 + i * 30), "Anti-aliased text makes greys", font=font("Inter-400", 22), fill="#000000")
    m = measure_colors_image(img)
    assert m.colors["canvas"] == "#ffffff"
    assert m.colors["ink"] == "#000000"
    lights = [srgb_to_lab(np.array([int(s.hex[i:i + 2], 16) for i in (1, 3, 5)]))[0] for s in m.palette]
    assert sum(s.share for s, L in zip(m.palette, lights) if 20 < L < 80) < 0.05


def test_roles_on_a_light_ui():
    m = measure_colors_image(ui_page())
    assert m.colors["canvas"] == "#fafaf7"
    assert m.colors["surface"] == "#f0efe9"  # ΔE ≈ 4 from the canvas: kept apart, exact
    assert m.colors["accent"] == "#533afd"
    assert m.colors["ink"] == "#111827"  # highest-contrast text, exact hex
    pairs = {c.pair: c for c in m.contrast}
    assert pairs["ink/canvas"].ratio > 15 and pairs["ink/canvas"].aa
    assert pairs["accent/canvas"].aa
    assert m.confidence >= 0.7


def test_roles_on_a_dark_ui():
    img = Image.new("RGB", (1000, 700), "#0b0d12")
    d = ImageDraw.Draw(img)
    for i in range(10):
        d.text((60, 80 + i * 30), "Ship features without the busywork every week", font=font("Inter-400", 20), fill="#e6e8ee")
    d.rounded_rectangle((60, 500, 280, 560), 28, fill="#22c55e")
    m = measure_colors_image(img)
    assert m.colors == {"canvas": "#0b0d12", "ink": "#e6e8ee", "accent": "#22c55e"}


def test_text_boxes_pick_the_body_ink_over_a_coloured_button():
    img = ui_page(ink="#1f2937", body="#1f2937")
    boxes = [(55, 175 + i * 30, 640, 205 + i * 30) for i in range(12)] + [(60, 600, 280, 656)]
    m = measure_colors_image(img, boxes)
    assert m.colors["ink"] == "#1f2937"


def test_low_contrast_ink_fails_aa():
    img = Image.new("RGB", (600, 300), "#ffffff")
    d = ImageDraw.Draw(img)
    for i in range(6):
        d.text((10, 10 + i * 40), "Light grey copy is hard to read", font=font("Inter-400", 30), fill="#9ca3af")
    m = measure_colors_image(img)
    check = next(c for c in m.contrast if c.pair == "ink/canvas")
    assert m.colors["ink"] == "#9ca3af"
    assert not check.aa and check.ratio == pytest.approx(2.54, abs=0.05)


def test_transparent_png_reads_as_on_white():
    img = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((0, 0, 49, 99), fill=(10, 20, 200, 255))
    assert set(extract_palette(img)) == {"#ffffff", "#0a14c8"}


@pytest.mark.parametrize("size", [(1, 1), (2, 3), (3, 3)])
def test_tiny_images_dont_break(size):
    img = Image.new("RGB", size, "#123456")
    assert extract_palette(img) == ["#123456"]
    assert measure_colors_image(img).colors["canvas"] == "#123456"


def test_photo_like_gradient_is_low_confidence():
    x = np.linspace(0, 255, 300)
    g = np.stack(np.meshgrid(x, x), -1).astype(np.uint8)
    img = Image.fromarray(np.dstack([g[..., 0], g[..., 1], np.full((300, 300), 128, np.uint8)]))
    assert measure_colors_image(img).confidence <= 0.6


# --- fonts: measuring lines ------------------------------------------------------------------

def test_coverage_is_linear_in_the_blend():
    px = np.full((10, 10, 3), 255, np.uint8)
    px[3:7, 2:8] = 0
    px[3:7, 8] = 128  # half-covered column
    cov = fonts.ink_coverage(px)
    assert cov[4, 4] == pytest.approx(1.0)
    assert cov[0, 0] == pytest.approx(0.0)
    assert cov[4, 8] == pytest.approx(0.5, abs=0.02)


def test_features_dont_depend_on_size_or_polarity():
    t = "Design systems for modern teams"
    small = fonts.line_features(line("Inter-400", 40, t), t).values
    big = fonts.line_features(line("Inter-400", 80, t), t).values
    inverted = fonts.line_features(line("Inter-400", 40, t, ink="#f5f5f5", bg="#101418"), t).values
    for v in (big, inverted):
        ok = ~np.isnan(small) & ~np.isnan(v)
        assert np.allclose(small[ok], v[ok], rtol=0.2, atol=0.03)


def test_x_height_is_measured_sub_pixel():
    t = "Hamburgefonstiv"
    f = fonts.line_features(line("Inter-400", 100, t), t)
    ttf = font("Inter-400", 100)
    _, top, _, bottom = ttf.getbbox("x")
    assert f.x_height == pytest.approx(bottom - top, abs=1.5)
    assert f.case == "lower"
    assert fonts.line_features(line("Inter-400", 60, "GET STARTED"), "GET STARTED").case == "upper"


def test_mono_measure_separates_fixed_and_proportional():
    t = "const board = await create(name)"
    mono = fonts.line_features(line("JetBrains_Mono-400", 24, t), t).values[fonts.FEATURES.index("mono")]
    prop = fonts.line_features(line("Inter-400", 24, t), t).values[fonts.FEATURES.index("mono")]
    assert mono < 0.08 < 0.15 < prop
    caps = fonts.line_features(line("Inter-400", 24, "LEARN MORE TODAY"), "LEARN MORE TODAY")
    assert np.isnan(caps.values[fonts.FEATURES.index("mono")])  # no narrow/wide letters: can't tell


def test_contrast_and_serifs_show_in_the_measurements():
    t = "Hamburgefonstiv quick"
    serif = dict(zip(fonts.FEATURES, fonts.line_features(line("Playfair_Display-700", 60, t), t).values))
    sans = dict(zip(fonts.FEATURES, fonts.line_features(line("Inter-400", 60, t), t).values))
    assert serif["contrast"] > 1.8 * sans["contrast"]
    assert serif["serif_foot"] > sans["serif_foot"]


def test_too_little_text_is_not_measured():
    assert fonts.line_features(line("Inter-400", 30, "Hi"), "Hi") is None
    assert fonts.line_features(np.full((20, 200, 3), 255, np.uint8), "nothing here") is None


# --- fonts: matching -------------------------------------------------------------------------

def test_reference_table_is_consistent():
    assert len(font_refs.FAMILIES) >= 80
    assert {c for _, c, _ in font_refs.FAMILIES} == set(fonts.CATEGORIES)
    assert all(len(e) == 4 + len(fonts.FEATURES) for e in font_refs.ENTRIES)
    used = {e[0] for e in font_refs.ENTRIES}
    assert used == set(range(len(font_refs.FAMILIES)))  # every family has measurements
    refs = fonts.references()
    assert np.isfinite(refs.scale).all() and (refs.scale > 0).all()


@pytest.mark.parametrize("name,size,category,family", [
    ("Lora-400", 40, "serif", None),  # serif for sure; its look-alikes are other book serifs
    ("Playfair_Display-700", 64, "serif", "Playfair Display"),
    ("JetBrains_Mono-400", 22, "mono", "JetBrains Mono"),
])
def test_guess_category_and_similar_fonts(name, size, category, family):
    texts = ["Build better products faster", "Sign in to continue reading"]  # not the references' wording
    lines = [(fonts.line_features(line(name, size, t), t), t) for t in texts]
    g = fonts.guess(lines)
    assert g.category == category
    if family:
        assert family in [s.family for s in g.similar_to]
    assert len(g.similar_to) == 3 and g.similar_to[0].score >= g.similar_to[-1].score
    assert 0 < g.confidence <= 1


def test_guess_estimates_size_and_weight():
    t = ["Build better products faster", "Sign in to continue reading"]
    g = fonts.guess([(fonts.line_features(line("Playfair_Display-700", 64, x), x), x) for x in t])
    assert 52 <= g.size <= 76
    assert g.weight >= 600
    g = fonts.guess([(fonts.line_features(line("Lora-400", 40, x), x), x) for x in t])
    assert 34 <= g.size <= 46
    assert g.weight <= 500


def page_lines():
    """A page drawn with known fonts plus its text lines (as OCR would return them)."""
    img = Image.new("RGB", (1200, 700), "#ffffff")
    d = ImageDraw.Draw(img)
    items = [("Playfair_Display-700", 80, (60, 40), "Design that ships"),
             ("Inter-400", 20, (60, 200), "Plan, build and launch products with a workspace"),
             ("Inter-400", 20, (60, 232), "that keeps everyone aligned without the meetings"),
             ("Inter-400", 20, (60, 264), "and long email threads nobody reads until too late"),
             ("JetBrains_Mono-400", 18, (60, 360), "npm install justcreate --save"),
             ("JetBrains_Mono-400", 18, (60, 390), "const board = await create(name)")]
    lines = []
    for name, size, (x, y), text in items:
        f = font(name, size)
        d.text((x, y), text, font=f, fill="#111111")
        l, t, r, b = d.textbbox((x, y), text, font=f)
        lines.append(fonts.TextLine(text=text, box=(l - 6, t - 6, r + 6, b + 6), score=0.99))
    return img, lines


def test_measure_fonts_image_assigns_roles_by_size():
    img, lines = page_lines()
    m = fonts.measure_fonts_image(img, lines)
    assert set(m.fonts) == {"display", "body", "mono"}
    assert m.fonts["display"].category == "serif"
    assert m.fonts["mono"].category == "mono"
    assert m.fonts["body"].category in ("grotesk", "geometric sans")
    assert m.fonts["display"].size > 2.5 * m.fonts["body"].size
    assert m.lines == 6 and 0 < m.confidence <= 1


def test_low_ocr_scores_and_no_text_give_nothing():
    img, lines = page_lines()
    for l in lines:
        l.score = 0.3
    assert fonts.measure_fonts_image(img, lines).fonts == {}
    assert fonts.measure_fonts_image(Image.new("RGB", (300, 200), "white"), []).confidence == 0


def test_ocr_reads_lines_with_boxes():
    """The real OCR models (shipped in the rapidocr wheel): a few seconds on first use."""
    img, expected = page_lines()
    read = fonts.read_text(img)
    texts = " ".join(l.text for l in read).replace(" ", "").lower()
    assert "designthatships" in texts
    big = max(read, key=lambda l: l.box[3] - l.box[1])
    assert big.box[1] < 60 and big.box[3] > 100  # the display line, in the image's pixels
    m = fonts.measure_fonts_image(img)  # the whole path, OCR included
    assert m.fonts["display"].category == "serif"
