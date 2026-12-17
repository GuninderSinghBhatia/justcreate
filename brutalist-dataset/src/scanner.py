"""Stage 4: rule-based brutalism scanner (no model, no browser).

scan_html(html) -> {"features": {...}, "brutalism_score": 0-100, "soft_ui_tells": [...]}

Reads every <style> block and inline style="" attribute plus the markup itself. Used on Tier A
pages now, and later on Tier B pages (render gate) and model outputs (eval harness).

    python -m src.scanner --scope pilot      # scans data/tierA/<domain>.html -> data/scan_tierA.jsonl
    python -m src.scanner --scope all
"""
from __future__ import annotations

import argparse
import json
import re

from bs4 import BeautifulSoup

from src.common import DATA, State, select_rows

STAGE = "scan"

RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
LEN_RE = re.compile(r"(-?\d*\.?\d+)(px|rem|em|vw|vh|pt|%)?")
COLOR_RE = re.compile(r"#[0-9a-f]{3,8}\b|rgba?\([^)]*\)|hsla?\([^)]*\)", re.I)
GRADIENT_RE = re.compile(r"(linear|radial|conic|repeating-linear|repeating-radial)-gradient\(", re.I)

SYSTEM_FONTS = {"system-ui", "-apple-system", "blinkmacsystemfont", "arial", "helvetica", "helvetica neue",
                "sans-serif", "segoe ui", "verdana", "tahoma", "trebuchet ms", "ui-sans-serif", "roboto",
                "inherit", "initial"}
MONO_FONTS = {"monospace", "courier", "courier new", "menlo", "consolas", "monaco", "sf mono", "ui-monospace",
              "lucida console", "andale mono", "source code pro", "ibm plex mono", "jetbrains mono",
              "space mono", "roboto mono", "fira mono", "fira code", "dejavu sans mono"}
SERIF_FONTS = {"serif", "times", "times new roman", "georgia", "garamond", "ui-serif", "baskerville",
               "palatino", "book antiqua", "cambria"}
# Utility classes that signal polished SaaS UI (Tailwind and friends).
SOFT_CLASS_RE = re.compile(r"\b(rounded-(xl|2xl|3xl|full)|shadow-(md|lg|xl|2xl)|bg-gradient-to-\w+|"
                           r"backdrop-blur(-\w+)?|bg-clip-text|from-\w+-\d+|ring-\d)\b")
RETRO_TAGS = ["font", "center", "marquee", "blink", "u", "tt", "big", "frame", "frameset"]


# ---------- CSS helpers ----------

def blended_gradients(css: str) -> int:
    """Ignore hard stripes. Treat unresolved stop positions as possible blends."""
    total = 0
    for match in GRADIENT_RE.finditer(css):
        # Hide nested function arguments so commas in rgb() and var() stay internal.
        depth, start, parts = 0, match.end(), []
        for i in range(start, len(css)):
            char = css[i]
            if not depth and char in ",)":
                parts.append(css[start:i].strip())
                if char == ")":
                    break
                start = i + 1
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
        if parts and re.match(r"^(to |from |at |circle\b|ellipse\b|in |closest-|farthest-|[-.\d])", parts[0]):
            parts.pop(0)
        previous = None
        for part in parts:
            positions = []
            while (stop := re.search(r"\s+(-?[\d.]+)([a-z%]*)$", part)):
                positions.insert(0, stop.group(1) + stop.group(2))
                part = part[:stop.start()].rstrip()
            if previous and previous[0] != part:
                if not positions or previous[1] != positions[0]:
                    total += 1
                    break
            previous = (part, positions[-1] if positions else None)
    return total


def to_px(value: str) -> float | None:
    m = LEN_RE.match(value.strip())
    if not m:
        return None
    n, unit = float(m.group(1)), (m.group(2) or "px")
    return {"px": n, "rem": n * 16, "em": n * 16, "pt": n * 1.333, "vw": n * 14.4, "vh": n * 9}.get(unit)


def css_rules(css: str) -> list[tuple[str, dict[str, str]]]:
    """Innermost rule blocks as (selector, {prop: value}). @media wrappers are looked through."""
    out = []
    for sel, body in RULE_RE.findall(COMMENT_RE.sub("", css)):
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                k, v = part.split(":", 1)
                decls[k.strip().lower()] = v.strip().lower().replace("!important", "").strip()
        out.append((sel.strip().lower(), decls))
    return out


def split_layers(value: str) -> list[str]:
    """Split a comma list (box-shadow layers, font stacks) without splitting inside parentheses."""
    parts, depth, cur = [], 0, ""
    for ch in value:
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth == 0:
            parts.append(cur); cur = ""
        else:
            cur += ch
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def shadow_kind(layer: str) -> str | None:
    """'hard' (offset, no blur), 'blur', or None (none / zero shadow)."""
    if layer in ("none", "initial", "unset", "inherit") or not layer:
        return None
    lengths = [to_px(t) for t in COLOR_RE.sub("", layer).replace("inset", "").split() if to_px(t) is not None]
    if len(lengths) < 2:
        return None
    ox, oy = lengths[0], lengths[1]
    blur = lengths[2] if len(lengths) > 2 else 0
    if blur and blur > 0:
        return "blur"
    return "hard" if (ox or oy) else None


def radius_px(value: str) -> float:
    vals = []
    for tok in value.replace("/", " ").split():
        if tok.endswith("%"):
            vals.append(999.0 if float(tok[:-1] or 0) >= 50 else float(tok[:-1]) * 2)
        else:
            px = to_px(tok)
            if px is not None:
                vals.append(px)
    return max(vals) if vals else 0.0


def font_class(stack: str) -> str:
    fams = [f.strip().strip("'\"").lower() for f in split_layers(stack)]
    if not fams or fams[0] in ("inherit", "initial", "unset"):
        return "inherit"
    first = fams[0]
    if first in MONO_FONTS or "mono" in first or "courier" in first:
        return "mono"
    if first in SERIF_FONTS:
        return "serif"
    if first in SYSTEM_FONTS:
        return "system"
    return "webfont"


# ---------- scanner ----------

def scan_html(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    css = "\n".join(s.get_text() for s in soup.find_all("style"))
    inline = [t.get("style") for t in soup.find_all(style=True)]
    rules = css_rules(css) + [("[style]", d) for d in (css_rules("x{" + s + "}")[0][1] for s in inline if s)]
    html_classes = " ".join(" ".join(t.get("class") or []) for t in soup.find_all(class_=True))

    f = {
        "hard_borders": 0, "thick_borders": 0, "radius_zero_or_tiny": 0, "radius_large": 0, "pill_radius": 0,
        "hard_shadows": 0, "blur_shadows": 0, "gradients": 0, "glass_blur": 0, "rounded_xl_cards": 0,
        "pill_badges": 0, "grid": 0, "flex": 0, "huge_type": 0, "tiny_type": 0, "uppercase": 0,
        "rotations": 0, "absolute_positioning": 0, "blend_modes": 0, "soft_utility_classes": 0,
        "fonts": {"system": 0, "mono": 0, "serif": 0, "webfont": 0},
    }
    colors: set[str] = set()
    styled_tags = set()
    for sel, d in rules:
        d = {k: v for k, v in d.items() if not k.startswith("--")}  # unused tokens (e.g. WordPress presets)
        if not d:
            continue
        styled_tags.update(re.findall(r"(?:^|[\s,>+~(])([a-z][a-z0-9]*)", sel))
        border_vals = [v for k, v in d.items() if re.fullmatch(r"(border(-(top|right|bottom|left))?|outline)", k)]
        for v in border_vals:
            if "solid" in v or "double" in v:
                w = next((to_px(t) for t in v.split() if to_px(t) is not None), 1.0)
                if w and w >= 1:
                    f["hard_borders"] += 1
                    f["thick_borders"] += w >= 3
        radius = radius_px(d["border-radius"]) if "border-radius" in d else None
        if radius is not None:
            if radius <= 4:
                f["radius_zero_or_tiny"] += 1
            elif radius >= 999:
                f["pill_radius"] += 1
            elif radius >= 8:
                f["radius_large"] += 1
        kinds = [shadow_kind(layer) for layer in split_layers(d.get("box-shadow", ""))]
        f["hard_shadows"] += kinds.count("hard")
        f["blur_shadows"] += kinds.count("blur")
        if any(shadow_kind(layer) == "blur" for layer in split_layers(d.get("text-shadow", ""))):
            f["blur_shadows"] += 1
        all_vals = " ".join(d.values())
        f["gradients"] += blended_gradients(all_vals)
        if "blur(" in d.get("backdrop-filter", "") + d.get("-webkit-backdrop-filter", "") + d.get("filter", ""):
            f["glass_blur"] += 1
        if radius is not None and 12 <= radius < 999 and "blur" in kinds:
            f["rounded_xl_cards"] += 1
        if radius is not None and radius >= 999 and ("padding" in d or "padding-left" in d) and \
                not re.search(r"\b(img|avatar|dot|circle)\b", sel):
            f["pill_badges"] += 1
        disp = d.get("display", "")
        f["grid"] += disp in ("grid", "inline-grid") or "grid-template-columns" in d
        f["flex"] += disp in ("flex", "inline-flex")
        if "font-size" in d:
            px = to_px(d["font-size"])
            if px is not None:
                f["huge_type"] += px >= 64
                f["tiny_type"] += 0 < px <= 11
        f["uppercase"] += d.get("text-transform") == "uppercase"
        f["rotations"] += "rotate(" in d.get("transform", "") or "writing-mode" in d
        f["absolute_positioning"] += d.get("position") in ("absolute", "fixed")
        f["blend_modes"] += "mix-blend-mode" in d
        if "font-family" in d and not sel.startswith("@font-face"):
            f["fonts"][font_class(d["font-family"])] = f["fonts"].get(font_class(d["font-family"]), 0) + 1
        for c in COLOR_RE.findall(all_vals):
            colors.add(c.replace(" ", "").lower())
    for named in re.findall(r"(?:^|[\s:,])(black|white|red|blue|yellow|lime|magenta|cyan|fuchsia|orange)\b", css.lower()):
        colors.add(named)

    # Utility classes count as the CSS they stand for.
    soft_classes = [m.group(0) for m in SOFT_CLASS_RE.finditer(html_classes)]
    f["soft_utility_classes"] = len(soft_classes)
    for c in soft_classes:
        if c.startswith("bg-gradient") or c.startswith("from-"):
            f["gradients"] += c.startswith("bg-gradient")
        elif c.startswith("shadow-"):
            f["blur_shadows"] += 1
        elif c.startswith("backdrop-blur"):
            f["glass_blur"] += 1
        elif c == "rounded-full":
            f["pill_badges"] += 1
        elif c.startswith("rounded-"):
            f["radius_large"] += 1
    for t in soup.find_all(class_=True):
        cls = " ".join(t.get("class") or [])
        if re.search(r"\brounded-(xl|2xl|3xl)\b", cls) and re.search(r"\bshadow-(md|lg|xl|2xl)\b", cls):
            f["rounded_xl_cards"] += 1
    # HTML presentational borders: <table border="1">, <hr>
    f["hard_borders"] += sum(1 for t in soup.find_all("table") if (t.get("border") or "0").strip() not in ("", "0"))
    f["hard_borders"] += min(1, len(soup.find_all("hr")))
    f["distinct_colors"] = len(colors)
    f["flat_palette"] = f["gradients"] == 0 and len(colors) <= 12
    tables = soup.find_all("table")
    f["tables"] = len(tables)
    f["table_layout"] = sum(1 for t in tables if t.find(["div", "img", "table", "h1", "h2", "ul"]) or not t.find("th"))
    f["retro_tags"] = sum(len(soup.find_all(t)) for t in RETRO_TAGS)
    f["default_link_style"] = "a" not in styled_tags
    f["unstyled_buttons"] = len(soup.find_all(["button", "input"])) if "button" not in styled_tags else 0
    paragraphs = [len(p.get_text(" ", strip=True)) for p in soup.find_all(["p", "div", "td"]) if not p.find(["p", "div", "td"])]
    f["longest_text_block"] = max(paragraphs, default=0)
    f["no_css"] = not rules

    score, tells = score_features(f, soft_classes)
    return {"features": f, "brutalism_score": score, "soft_ui_tells": tells}


def score_features(f: dict, soft_classes: list) -> tuple[int, list[str]]:
    tells = []
    for key, label in (("gradients", "gradient"), ("blur_shadows", "blur shadow"), ("glass_blur", "glass/backdrop blur"),
                       ("rounded_xl_cards", "rounded-xl card with soft shadow"), ("pill_badges", "pill badge"),
                       ("radius_large", "large border-radius")):
        if f[key]:
            tells.append(f"{label} x{f[key]}")

    fonts = f["fonts"]
    plain_fonts = fonts["system"] + fonts["mono"] + fonts["serif"]
    score = 40.0
    score += min(15, 4 * f["hard_borders"]) + min(5, 2 * f["thick_borders"])
    score += min(8, 4 * f["hard_shadows"])
    if f["radius_large"] + f["pill_radius"] == 0:
        score += 6
    if plain_fonts > fonts["webfont"]:
        score += 10
    elif plain_fonts:
        score += 4
    score += 5 if f["gradients"] == 0 else 0
    score += 3 if f["flat_palette"] else 0
    score += min(8, 4 * f["huge_type"])
    score += min(6, 3 * f["table_layout"] + 2 * f["retro_tags"])
    score += 4 if f["default_link_style"] else 0
    score += min(5, 2 * f["grid"] + f["rotations"] + f["blend_modes"])
    score += 6 if f["no_css"] else 0
    # soft-UI penalties
    score -= min(15, 5 * f["gradients"])
    score -= min(12, 3 * f["blur_shadows"])
    score -= min(10, 5 * f["glass_blur"])
    score -= min(15, 6 * f["rounded_xl_cards"])
    score -= min(8, 4 * f["pill_badges"])
    score -= min(10, 1.5 * f["radius_large"])
    return max(0, min(100, round(score))), tells


# ---------- CLI ----------

def main() -> None:
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scope", default="pilot", help="pilot | all | comma-separated domains")
    ap.add_argument("--tier", choices=("tierA", "tierB"), default="tierA")
    args = ap.parse_args()
    state = State()
    results = []
    for r in select_rows(args.scope):
        path = DATA / args.tier / f"{r['domain']}.html"
        if not path.exists():
            continue
        res = scan_html(path.read_text(encoding="utf-8"))
        results.append({"domain": r["domain"], **res})
        state.set(STAGE if args.tier == "tierA" else "scan_tierB", r["domain"], "ok", str(res["brutalism_score"]))
    out = DATA / f"scan_{args.tier}{'' if args.scope == 'all' else '_' + ('pilot' if args.scope == 'pilot' else 'custom')}.jsonl"
    with open(out, "w", encoding="utf-8") as fh:
        for res in results:
            fh.write(json.dumps(res) + "\n")
    print(f"scanned {len(results)} pages -> {out.name}")
    for res in sorted(results, key=lambda x: -x["brutalism_score"]):
        f = res["features"]
        print(f"{res['brutalism_score']:>3}  {res['domain']:<26} borders {f['hard_borders']:>2}  hard-shadow {f['hard_shadows']}  "
              f"fonts {f['fonts']}  huge-type {f['huge_type']}  tells: {', '.join(res['soft_ui_tells']) or '-'}")


if __name__ == "__main__":
    main()
