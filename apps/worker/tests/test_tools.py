"""Color Tool, Font Tool (Stage A + B) and their HTTP routes."""

import base64
import io
import struct
from pathlib import Path

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from worker import font_match, measure, tools, tools_api

FONTS = Path(__file__).parent / "fixtures" / "fonts"
ocr = pytest.mark.skipif(not measure.ocr_available(), reason="rapidocr not installed")


def font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"{name}.ttf"), size)


def page(bg="#fafaf7", ink="#111827", cta="#533afd") -> Image.Image:
    img = Image.new("RGB", (1000, 700), bg)
    d = ImageDraw.Draw(img)
    d.text((60, 60), "Build faster products", font=font("Inter-400", 56), fill=ink)
    for i in range(8):
        d.text((60, 180 + i * 30), "The quick brown fox jumps over the lazy dog again", font=font("Inter-400", 18), fill=ink)
    d.rounded_rectangle((60, 500, 300, 560), 12, fill=cta)
    d.text((95, 515), "Get started", font=font("Inter-400", 22), fill="#ffffff")
    return img


def png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# --- colour maths --------------------------------------------------------------------------------

def test_colour_info_notations():
    info = tools.colour_info("#ff0000")
    assert info["rgb"] == [255, 0, 0]
    assert info["hsl"] == [0, 100, 50]
    L, C, h = info["oklch"]
    assert L == pytest.approx(0.628, abs=0.002) and C == pytest.approx(0.2577, abs=0.002) and h == pytest.approx(29.2, abs=0.3)
    assert tools.colour_info("#ffffff")["oklch"][0] == pytest.approx(1.0, abs=1e-3)


def test_contrast_grades():
    assert tools.contrast("#000000", "#ffffff")["wcag"] == "AAA"
    assert tools.contrast("#767676", "#ffffff")["wcag"] == "AA"
    assert tools.contrast("#949494", "#ffffff")["wcag"] == "AA large"
    assert tools.contrast("#cccccc", "#ffffff")["wcag"] == "fail"
    with pytest.raises(tools.ToolError):
        tools.contrast("red", "#fff")


def test_temperature_and_harmony():
    warm = [{"hex": "#ffffff", "pct": 70}, {"hex": "#e03131", "pct": 20}, {"hex": "#f2c94c", "pct": 10}]
    cool = [{"hex": "#0b0b0f", "pct": 70}, {"hex": "#2f6fed", "pct": 30}]
    grey = [{"hex": "#ffffff", "pct": 80}, {"hex": "#222222", "pct": 20}]
    assert tools.temperature(warm) == "warm"
    assert tools.temperature(cool) == "cool"
    assert tools.temperature(grey) == "neutral"
    assert tools.harmony(grey) == ["neutral"]
    assert tools.harmony(cool) == ["monochrome"]
    assert "analogous" in tools.harmony(warm)
    assert "complementary" in tools.harmony([{"hex": "#2f6fed", "pct": 30}, {"hex": "#ed9a2f", "pct": 30}])
    tri = [{"hex": "#e03131", "pct": 20}, {"hex": "#2fb344", "pct": 20}, {"hex": "#3b3be0", "pct": 20}]
    assert "triadic" in tools.harmony(tri)


def test_pick_exact_pixel_and_radius():
    img = Image.new("RGB", (20, 20), "#123456")
    img.putpixel((5, 5), (255, 0, 0))
    assert tools.pick(img, 5, 5)["hex"] == "#ff0000"
    assert tools.pick(img, 5, 5, radius=3)["hex"] == "#123456"  # the most common colour around it
    with pytest.raises(tools.ToolError):
        tools.pick(img, 40, 2)


def test_merge_palettes_dedupes_and_ranks_by_references():
    a = [{"hex": "#ffffff", "pct": 80}, {"hex": "#ff4d2e", "pct": 5}]
    b = [{"hex": "#fefefe", "pct": 70}, {"hex": "#111111", "pct": 20}]
    c = [{"hex": "#ffffff", "pct": 60}, {"hex": "#ff4d2f", "pct": 30}]
    merged = tools.merge_palettes([a, b, c])
    assert merged[0]["hex"] == "#ffffff" and merged[0]["refs"] == 3  # #fefefe merged into it
    assert {"hex": "#ff4d2f", "refs": 2, "pct": 11.7} in merged  # the more-used variant names it
    assert merged[-1]["hex"] == "#111111"


def test_exports():
    roles = {"canvas": "#0b0b0f", "cta": "#ff4d2e"}
    palette = [{"hex": "#0b0b0f"}, {"hex": "#7c5cff"}]
    css = tools.export(roles, palette, "css")
    assert "--color-canvas: #0b0b0f;" in css and "--color-palette-1: #7c5cff;" in css and css.count("#0b0b0f") == 1
    assert "'cta': '#ff4d2e'," in tools.export(roles, palette, "tailwind")
    assert '"$value": "#ff4d2e"' in tools.export(roles, palette, "json")
    ase = tools.export(roles, palette, "ase")
    assert ase[:4] == b"ASEF" and struct.unpack(">I", ase[8:12])[0] == 3
    with pytest.raises(tools.ToolError):
        tools.export({"x": "url(evil)"}, [], "css")
    with pytest.raises(tools.ToolError):
        tools.export(roles, palette, "sketch")


def test_crop_region_clamps_and_refuses_tiny():
    img = Image.new("RGB", (100, 80))
    crop, offset = tools.crop_region(img, [90, 70, 200, 200])
    assert crop.size == (10, 10) and offset == (90, 70)
    with pytest.raises(tools.ToolError):
        tools.crop_region(img, [10, 10, 12, 12])


def test_load_image_refuses_non_images():
    with pytest.raises(tools.ToolError):
        tools.load_image(b"not an image")
    assert tools.load_image(png(Image.new("RGBA", (8, 8)))).mode == "RGB"


# --- Color Tool ----------------------------------------------------------------------------------

def test_color_tool_roles_are_exact_pixels():
    img = page()
    boxes = [(60, 60, 640, 130), *[(60, 180 + i * 30, 560, 200 + i * 30) for i in range(8)], (95, 515, 230, 545)]
    out = tools.color_tool(img, text_boxes=boxes)
    assert out["roles"]["canvas"] == "#fafaf7"
    assert out["roles"]["ink"] == "#111827"
    assert out["roles"]["cta"] == "#533afd"
    assert out["contrast"][0]["pair"] == "ink/canvas" and out["contrast"][0]["wcag"] == "AAA"
    assert out["mode"] == "light" and out["temperature"] in ("cool", "neutral")
    hexes = {p["hex"] for p in out["palette"]}
    assert {"#fafaf7", "#533afd"} <= hexes
    assert next(p for p in out["palette"] if p["hex"] == "#fafaf7")["role"] == "canvas"


def test_color_tool_region_and_k():
    img = page()
    out = tools.color_tool(img, region=[60, 500, 300, 560], k=2, text_boxes=[])
    assert out["region"] == [60, 500, 300, 560]
    assert out["roles"]["canvas"] == "#533afd"  # inside the button its colour is the canvas
    assert len(out["palette"]) <= 2


def test_color_tool_prefers_dom_roles():
    dom = {"version": 1, "source": "dom", "scope": "viewport",
           "colors": {"canvas": "#ffffff", "ink": "#222222", "cta": "#ff385c", "ctaText": "#ffffff"},
           "confidence": {"colors": 0.95}}
    out = tools.color_tool(page(), dom=dom, text_boxes=[])
    assert out["source"] == "dom"
    assert out["roles"]["cta"] == "#ff385c" and out["roles"]["cta_text"] == "#ffffff"
    assert {"pair": "cta_text/cta", "ratio": 3.52, "wcag": "AA large"} in out["contrast"]


# --- Font Tool, Stage B --------------------------------------------------------------------------

def render(name: str, size: int, text: str) -> np.ndarray:
    f = font(name, size)
    left, top, right, bottom = f.getbbox(text)
    img = Image.new("RGB", (right - left + 12, bottom - top + 12), "#ffffff")
    ImageDraw.Draw(img).text((6 - left, 6 - top), text, font=f, fill="#111111")
    return np.asarray(img)


FIXTURES = {"Inter": ("Inter-400", 400), "JetBrains Mono": ("JetBrains_Mono-400", 400),
            "Lora": ("Lora-400", 400), "Playfair Display": ("Playfair_Display-700", 700)}


def test_stage_b_picks_the_rendered_font(monkeypatch):
    monkeypatch.setattr(font_match, "font_files",
                        lambda fam: {FIXTURES[fam][1]: FONTS / f"{FIXTURES[fam][0]}.ttf"} if fam in FIXTURES else {})
    text = "Design systems for teams"
    for family, (file, _) in FIXTURES.items():
        crop = render(file, 28, text)
        ranked = font_match.rerank([], [(crop, text, 1.0)], extra=list(FIXTURES))
        assert ranked[0][0] == family


def test_stage_b_similarity_is_one_for_identical_strips():
    strip = font_match.crop_strip(render("Inter-400", 30, "Hamburgefonstiv"))
    assert font_match.similarity(strip, strip) == pytest.approx(1.0, abs=1e-4)
    wider = np.repeat(strip, 2, axis=1)  # twice as wide: far outside the width penalty
    assert font_match.similarity(strip, wider) < 0.4


def test_stage_b_skips_lines_it_cannot_compare():
    assert font_match.rerank([("Inter", 0.5)], []) is None
    assert font_match.score_line(np.zeros((32, 100), np.float32), "x" * 200, ["Inter"]) == {}


@ocr
def test_font_tool_boxes_roles_and_disclaimer():
    out = tools.font_tool(page())
    assert out["tool"] == "font" and out["source"] == "pixels"
    assert out["disclaimer"].startswith("similar to")
    texts = [l["text"] for l in out["lines"]]
    assert any("Build faster" in t for t in texts)
    big = next(l for l in out["lines"] if "Build faster" in l["text"])
    x0, y0, x1, y1 = big["bbox"]
    assert 40 <= x0 <= 80 and 50 <= y0 <= 90 and x1 > 500
    assert big["role"] == "display"
    assert "body" in out["roles"]
    for line in out["lines"]:
        if line["confidence"] < tools.FONT_MIN_CONFIDENCE:
            assert line["candidates"] == []  # below the threshold: the category only


@ocr
def test_font_tool_region_offsets_boxes():
    out = tools.font_tool(page(), region=[40, 160, 800, 440])
    assert out["lines"] and all(l["bbox"][1] >= 160 for l in out["lines"])


@ocr
def test_font_tool_dom_names_the_font():
    dom = {"version": 1, "source": "dom", "scope": "viewport",
           "fonts": {"body": {"family": "Inter", "size": 18, "weight": 400}}}
    out = tools.font_tool(page(), dom=dom)
    assert out["roles"]["body"]["family"] == "Inter" and out["roles"]["body"]["from"] == "dom"
    assert out["pairing"]["body"] == "Inter" and out["disclaimer"] is None


# --- HTTP ----------------------------------------------------------------------------------------

class FakeSessions:
    def valid(self, session):
        return session == "good"


@pytest.fixture
def client():
    app = FastAPI()
    tools_api.mount(app, token="tok", sessions=FakeSessions())
    return TestClient(app, base_url="http://127.0.0.1")


def b64(img: Image.Image) -> str:
    return base64.b64encode(png(img)).decode()


def test_api_needs_the_token(client):
    assert client.post("/tools/contrast", json={"a": "#000000", "b": "#ffffff"}).status_code == 403
    assert client.post("/tools/contrast", json={"a": "#000000", "b": "#ffffff"},
                       headers={"x-justcreate-sync": "nope"}).status_code == 403
    r = client.post("/tools/contrast", json={"a": "#000000", "b": "#ffffff"}, headers={"x-justcreate-sync": "tok"})
    assert r.status_code == 200 and r.json()["ratio"] == 21.0


def test_api_refuses_other_hosts():
    app = FastAPI()
    tools_api.mount(app, token="tok")
    other = TestClient(app, base_url="http://evil.example")
    assert other.post("/tools/contrast", json={}, headers={"x-justcreate-sync": "tok"}).status_code == 403


def test_api_ui_session(client):
    body = {"a": "#000000", "b": "#ffffff"}
    assert client.post("/ui/api/tools/contrast", json=body).status_code == 401
    client.cookies.set("jc_ui", "good")
    assert client.post("/ui/api/tools/contrast", json=body).status_code == 401  # no UI header
    r = client.post("/ui/api/tools/contrast", json=body, headers={"X-JustCreate-UI": "1"})
    assert r.status_code == 200
    r = client.post("/ui/api/tools/contrast", json=body, headers={"X-JustCreate-UI": "1", "origin": "https://evil.example"})
    assert r.status_code == 403


def test_api_color_pick_export(client):
    h = {"x-justcreate-sync": "tok"}
    img = Image.new("RGB", (60, 40), "#0b0b0f")
    ImageDraw.Draw(img).rectangle((0, 0, 20, 40), fill="#ff4d2e")
    r = client.post("/tools/color", json={"image": "data:image/png;base64," + b64(img), "k": 4}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["roles"]["canvas"] == "#0b0b0f"
    r = client.post("/tools/pick", json={"image": b64(img), "x": 5, "y": 5}, headers=h)
    assert r.json()["hex"] == "#ff4d2e"
    r = client.post("/tools/export", json={"roles": {"canvas": "#0B0B0F"}, "format": "css"}, headers=h)
    assert r.status_code == 200 and "--color-canvas: #0b0b0f;" in r.text and r.headers["content-type"].startswith("text/css")
    r = client.post("/tools/palette", json={"palettes": [[{"hex": "#ffffff", "pct": 90}], [{"hex": "#ffffff", "pct": 50}]]}, headers=h)
    assert r.json()["palette"][0] == {"hex": "#ffffff", "refs": 2, "pct": 70.0}


def test_api_bad_input_is_a_400(client):
    h = {"x-justcreate-sync": "tok"}
    assert client.post("/tools/color", json={"image": "%%%"}, headers=h).status_code == 400
    assert client.post("/tools/color", json={"image": base64.b64encode(b"nope").decode()}, headers=h).status_code == 400
    assert client.post("/tools/pick", json={"image": b64(Image.new("RGB", (8, 8)))}, headers=h).status_code == 400
    assert client.post("/tools/nope", json={}, headers=h).status_code == 404
    assert client.post("/tools/color", content=b"[1]", headers={**h, "content-type": "application/json"}).status_code == 400
