"""Download Fontshare families for the Font Tool's Stage B (worker/font_match.py FONTSHARE).

    cd apps/worker && uv run python tools/fetch_fontshare.py [--dir DIR]

Fontshare (Indian Type Foundry) fonts are free for personal and commercial use under the ITF Free
Font License. They are only read on this machine to render a few words for comparison; nothing is
shipped or redistributed. Static OTF/TTF weights are kept as <dir>/fontshare/Family_Name-<weight>.otf
(default dir: font_match.font_dir(), the same cache as the Google Fonts files).
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from worker import font_match  # noqa: E402

URL = "https://api.fontshare.com/v2/fonts/download/{slug}"
WEIGHT_NAMES = {"thin": 100, "extralight": 200, "light": 300, "regular": 400, "medium": 500, "semibold": 600,
                "bold": 700, "extrabold": 800, "black": 900}


def fetch(family: str, out: Path) -> list[int]:
    slug = family.lower().replace(" ", "-")
    req = urllib.request.Request(URL.format(slug=slug), headers={"User-Agent": "justcreate-font-tools"})
    data = urllib.request.urlopen(req, timeout=60).read()
    got = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            m = re.search(r"/(?:OTF|TTF)/[^/]+-([A-Za-z]+)\.(otf|ttf)$", name)
            if not m or "italic" in m.group(1).lower() or "variable" in m.group(1).lower():
                continue
            weight = WEIGHT_NAMES.get(m.group(1).lower())
            if weight is None or weight in got:
                continue
            (out / f"{family.replace(' ', '_')}-{weight}.{m.group(2)}").write_bytes(z.read(name))
            got.append(weight)
    return sorted(got)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", type=Path, default=font_match.font_dir())
    out = ap.parse_args().dir / "fontshare"
    out.mkdir(parents=True, exist_ok=True)
    for family in font_match.FONTSHARE:
        try:
            weights = fetch(family, out)
            print(f"  {family:18} {weights}", file=sys.stderr)
        except Exception as err:  # noqa: BLE001
            print(f"  ! {family}: {err}", file=sys.stderr)


if __name__ == "__main__":
    main()
