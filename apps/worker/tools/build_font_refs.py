"""Build worker/font_refs.py: letterform measurements of Google Fonts, the references that
worker/fonts.py matches text in images against.

    cd apps/worker && uv run python tools/build_font_refs.py [--cache DIR] [--eval-only]

Downloads each family's static TTFs from the Google Fonts CSS API (cached, default
~/.cache/justcreate/google-fonts), renders sample lines at several sizes, weights and both cases,
measures them with the same code that measures images (fonts.line_features) and writes the
averages. The font files themselves are not shipped, only the numbers.

Then prints an honest check on lines in wording the references never saw: the category for
families the classifier and the neighbours never saw (17 folds of families), and whether the
family itself is in the top 3 when it is known.
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from worker import fonts  # noqa: E402

FAMILIES: list[tuple[str, str]] = [
    # serif
    *[(f, "serif") for f in (
        "Playfair Display", "Merriweather", "Lora", "Libre Baskerville", "EB Garamond", "Cormorant Garamond",
        "Source Serif 4", "Crimson Pro", "DM Serif Display", "Fraunces", "Instrument Serif", "Noto Serif",
        "PT Serif", "Roboto Slab", "Bitter", "Libre Caslon Text", "Newsreader", "Spectral")],
    # geometric sans
    *[(f, "geometric sans") for f in (
        "Montserrat", "Poppins", "Jost", "Outfit", "Urbanist", "Lexend", "DM Sans", "Sora", "Plus Jakarta Sans",
        "Quicksand", "Nunito", "Raleway", "Questrial", "Red Hat Display", "Manrope", "Kumbh Sans")],
    # grotesk / neo-grotesk / humanist sans
    *[(f, "grotesk") for f in (
        "Inter", "Roboto", "Open Sans", "Lato", "Work Sans", "IBM Plex Sans", "Source Sans 3", "Noto Sans",
        "Arimo", "Public Sans", "Archivo", "Space Grotesk", "Hanken Grotesk", "Schibsted Grotesk", "Figtree",
        "Fira Sans", "PT Sans", "Barlow", "Geist", "Instrument Sans", "Onest", "Rubik", "Karla")],
    # mono
    *[(f, "mono") for f in (
        "JetBrains Mono", "Fira Code", "Roboto Mono", "IBM Plex Mono", "Source Code Pro", "Space Mono", "DM Mono",
        "Inconsolata", "Courier Prime", "Geist Mono", "Ubuntu Mono")],
    # display, script, handwriting
    *[(f, "display") for f in (
        "Bebas Neue", "Anton", "Oswald", "Abril Fatface", "Lobster", "Pacifico", "Archivo Black", "Righteous",
        "Bungee", "Alfa Slab One", "Permanent Marker", "Caveat", "Dancing Script", "Press Start 2P", "Syne",
        "Unbounded", "Big Shoulders Display")],
]
WEIGHTS = (300, 400, 500, 700, 900)
SIZES = (13, 16, 21, 30, 46, 72)  # font size, px
TEXTS = {"lower": ["Hamburgefonstiv", "The quick brown fox jumps over", "Design systems for modern teams",
                   "Get started with your workspace", "pricing and plans billed monthly"],
         "upper": ["GET STARTED NOW", "PRICING AND PLANS", "THE NEW STANDARD"]}
EVAL_TEXTS = {"lower": ["Build better products faster", "Sign in to continue reading"], "upper": ["LEARN MORE TODAY"]}
CSS = "https://fonts.googleapis.com/css2?family={family}:wght@{weight}"


def download(family: str, weight: int, cache: Path) -> Path | None:
    path = cache / f"{family.replace(' ', '_')}-{weight}.ttf"
    if path.exists():
        return path if path.stat().st_size else None
    url = CSS.format(family=family.replace(" ", "+"), weight=weight)
    try:  # a non-browser user agent gets TrueType links
        css = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "curl/8"}), timeout=30).read().decode()
        ttf = re.search(r"url\((https://[^)]+\.ttf)\)", css)
        data = urllib.request.urlopen(ttf.group(1), timeout=60).read() if ttf else b""
    except Exception:  # 400 = the family has no such weight
        data = b""
    path.write_bytes(data)
    return path if data else None


def render(font: ImageFont.FreeTypeFont, text: str) -> np.ndarray:
    left, top, right, bottom = font.getbbox(text)
    pad = max(4, font.size // 4)
    img = Image.new("RGB", (right - left + 2 * pad, bottom - top + 2 * pad), "white")
    ImageDraw.Draw(img).text((pad - left, pad - top), text, font=font, fill="black")
    return np.asarray(img)


def measure(path: Path, size: int, texts: list[str]) -> tuple[np.ndarray, float] | None:
    font = ImageFont.truetype(str(path), size)
    rows, xhs = [], []
    for t in texts:
        f = fonts.line_features(render(font, t), t)
        if f is not None:
            rows.append(f.values)
            xhs.append(f.x_height)
    if not rows:
        return None
    with np.errstate(all="ignore"):
        import warnings
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmean(np.array(rows), axis=0), float(np.mean(xhs))


def x_height_em(path: Path) -> float:
    font = ImageFont.truetype(str(path), 400)
    _, top, _, bottom = font.getbbox("x")
    return round((bottom - top) / 400, 4)


def build(cache: Path) -> tuple[list, list]:
    families, entries = [], []
    for fi, (family, category) in enumerate(FAMILIES):
        paths = {w: download(family, w, cache) for w in WEIGHTS}
        paths = {w: p for w, p in paths.items() if p}
        if not paths:
            print(f"  ! {family}: not found", file=sys.stderr)
            families.append((family, category, 0.5))
            continue
        base = paths.get(400) or next(iter(paths.values()))
        families.append((family, category, x_height_em(base)))
        for w, p in paths.items():
            for case, texts in TEXTS.items():
                for size in SIZES:
                    m = measure(p, size, texts)
                    if m:
                        vals, xh = m
                        entries.append([fi, w, int(case == "upper"), round(xh, 2),
                                        *[None if np.isnan(v) else round(float(v), 4) for v in vals]])
        print(f"  {family:24} {category:15} weights {sorted(paths)}", file=sys.stderr)
    return families, entries


def write(families: list, entries: list) -> None:
    out = ROOT / "worker" / "font_refs.py"
    lines = ['"""Generated by tools/build_font_refs.py: do not edit.',
             "",
             "Letterform measurements of Google Fonts (fonts.FEATURES order) rendered at several sizes,",
             'weights and both cases. FAMILIES: (name, category, x-height in em). ENTRIES: family index,',
             'weight, caps (1) or lowercase (0), x-height in px, then the measurements (None = not measurable)."""',
             "",
             "FAMILIES = ["]
    lines += [f"    {f!r}," for f in families]
    lines += ["]", "ENTRIES = ["]
    lines += ["    [" + ",".join("None" if v is None else repr(v) for v in e) + "]," for e in entries]
    lines += ["]", ""]
    out.write_text("\n".join(lines), "utf-8")
    print(f"wrote {out} ({len(families)} families, {len(entries)} entries)", file=sys.stderr)


def evaluate(cache: Path, folds: int = 17) -> None:
    """Held-out wording. Category: families split into folds, each fold's families removed from the
    neighbours and from the classifier's training. Family: in the top 3 with all references kept."""
    from sklearn.model_selection import GroupKFold

    fonts._refs_cache = None
    refs = fonts.references()
    fold_of = {}
    for k, (_, test) in enumerate(GroupKFold(folds).split(np.zeros(len(FAMILIES)), groups=np.arange(len(FAMILIES)))):
        fold_of.update({int(t): k for t in test})
    held_refs = {k: _without(refs, [f for f, kk in fold_of.items() if kk == k]) for k in range(folds)}
    n = cat_ok = top3 = 0
    by_case: dict[str, list[int]] = {}
    confusion: dict[tuple[str, str], int] = {}
    for fi, (family, category) in enumerate(FAMILIES):
        for w in (400, 700):
            p = cache / f"{family.replace(' ', '_')}-{w}.ttf"
            if not p.exists() or not p.stat().st_size:
                continue
            for case, texts in EVAL_TEXTS.items():
                for size in (16, 30, 60):
                    font = ImageFont.truetype(str(p), size)
                    lines = [(f, t) for t in texts if (f := fonts.line_features(render(font, t), t))]
                    if not lines:
                        continue
                    kept = fonts.guess(lines, refs)
                    held = fonts.guess(lines, held_refs[fold_of[fi]])
                    n += 1
                    cat_ok += held.category == category
                    by_case.setdefault(case, []).append(held.category == category)
                    top3 += family in [s.family for s in kept.similar_to]
                    confusion[(category, held.category)] = confusion.get((category, held.category), 0) + 1
    print(f"\nheld-out lines: {n}")
    print(f"category right, family unseen: {cat_ok / n:.0%}")
    print(f"family in top 3, family known: {top3 / n:.0%}")
    for case, oks in by_case.items():
        print(f"  category, {case}case lines: {sum(oks) / len(oks):.0%} of {len(oks)}")
    cats = fonts.CATEGORIES
    print("\nconfusion (rows = true, columns = guessed, family unseen):")
    print(" " * 16 + "".join(f"{c[:10]:>11}" for c in cats))
    for a in cats:
        print(f"{a:16}" + "".join(f"{confusion.get((a, b), 0):>11}" for b in cats))


def _without(refs: fonts._Refs, families: list[int]) -> fonts._Refs:
    keep = ~np.isin(refs.fam, families)
    return fonts._Refs(families=refs.families, categories=refs.categories, x_height_em=refs.x_height_em,
                       fam=refs.fam[keep], weight=refs.weight[keep], case=refs.case[keep],
                       x_height=refs.x_height[keep], values=refs.values[keep], scale=refs.scale)  # classifier retrained


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", type=Path, default=Path.home() / ".cache" / "justcreate" / "google-fonts")
    ap.add_argument("--eval-only", action="store_true")
    args = ap.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    if not args.eval_only:
        write(*build(args.cache))
    evaluate(args.cache)


if __name__ == "__main__":
    main()
