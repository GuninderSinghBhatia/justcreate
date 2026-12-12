"""Dataset rebuild (spec §5 Phase 14): the 511 screenshot → DESIGN.md pairs, re-rendered, measured
and aligned, so the fine-tuned model learns to copy the Measured JSON and write only the taste.

    cd apps/worker
    uv run --group dataset python ../../training/build_dataset.py sites           # out/sites.json
    (cd ../../training && node render_sites.mjs --sites out/sites.json --out out/render)
    uv run --group dataset python ../../training/build_dataset.py build [--pixels-fallback] [--push REPO]

Per row:
  1. The site's render (training/render_sites.mjs): a fresh screenshot and DomMeasured from the
     extension's own DOM tools. worker.measure.from_dom turns it into the Measured model the
     worker uses at inference.
     A site that is blocked or fails is dropped, or with --pixels-fallback measured from the old
     screenshot's pixels (worker.measure.from_pixels: colours exact, fonts as look-alikes).
  2. Input: the same instruction for every row + worker.measure.prompt_block(measured), the exact
     block the worker puts in its prompts.
  3. Target: align.align(): canonical front matter from the measured values, prose hexes and font
     families snapped. Rows whose old DESIGN.md doesn't know the page's main colours
     (role_agreement < --min-role-agreement: the site was redesigned, or a different page) are
     dropped; every kept target must score 1.0 on align.value_fidelity.
  4. Splits: the original train/test (by brand) are kept, so the test brands stay unseen.

Output (ImageFolder, like the source): <out>/{train,test}/<brand>.png + metadata.jsonl, report.json
and a dataset card README.md. --push uploads it as a private dataset repo.
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageStat

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import align  # noqa: E402
from worker.measure import Measured, from_dom, measure  # noqa: E402

SOURCE_REPO = "guninder07/screenshot-to-design-md"
SPLITS = ("train", "test")
WIDTH = 768  # the source dataset's image width
MIN_ROLE_AGREEMENT = 0.5


def resolve_source(source: str) -> tuple[Path, str]:
    """A local ImageFolder dir, or a dataset repo id downloaded (cached) from the Hub."""
    p = Path(source).expanduser()
    if p.is_dir():
        return p, "local"
    from huggingface_hub import snapshot_download

    path = Path(snapshot_download(source, repo_type="dataset"))
    return path, path.name  # the snapshot dir is the commit hash


def load_rows(src: Path) -> dict[str, list[dict]]:
    rows = {}
    for split in SPLITS:
        meta = src / split / "metadata.jsonl"
        rows[split] = [json.loads(line) for line in meta.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows


def write_sites(rows: dict[str, list[dict]], path: Path) -> int:
    sites = [{"brand": r["brand"], "website": r["website"]} for split in SPLITS for r in rows[split]]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sites, indent=0), encoding="utf-8")
    return len(sites)


def blank(image: Image.Image) -> bool:
    """An empty or almost uniform screenshot (a white page that never rendered)."""
    stat = ImageStat.Stat(image.convert("L").resize((64, 64)))
    return stat.stddev[0] < 4


def resize(image: Image.Image) -> Image.Image:
    image = image.convert("RGB")
    if image.width == WIDTH:
        return image
    return image.resize((WIDTH, max(1, round(image.height * WIDTH / image.width))), Image.LANCZOS)


def measure_row(row: dict, render_dir: Path, src_split: Path, pixels_fallback: bool
                ) -> tuple[Measured | None, Image.Image | None, dict, str | None]:
    """(measured, screenshot, render info, drop reason)."""
    info_path = render_dir / "render.json"
    info = json.loads(info_path.read_text(encoding="utf-8")) if info_path.exists() else {}
    reason = None
    if not info:
        reason = "not rendered"
    elif info.get("error"):
        reason = "render error"
    elif info.get("blocked"):
        reason = "blocked"
    else:
        dom_path, shot_path = render_dir / "dom.json", render_dir / "shot.png"
        m = from_dom(json.loads(dom_path.read_text(encoding="utf-8"))) if dom_path.exists() else None
        if m is None or not m.colors:
            reason = "no DOM measurement"
        elif not shot_path.exists():
            reason = "no screenshot"
        else:
            shot = Image.open(shot_path)
            shot.load()
            if blank(shot):
                reason = "blank screenshot"
            else:
                return m, resize(shot), info, None
    if not pixels_fallback:
        return None, None, info, reason
    old = Image.open(src_split / row["file_name"])
    old.load()
    m = measure(old, fonts=True)
    if m is None or not m.colors:
        return None, None, info, reason + " (pixels failed)"
    info = {**info, "fallback": reason}
    return m, resize(old), info, None


def build(args: argparse.Namespace) -> int:
    src, revision = resolve_source(args.source)
    rows = load_rows(src)
    render, out = Path(args.render), Path(args.out)
    if out.exists():
        if not args.overwrite:
            sys.exit(f"{out} exists: pass --overwrite to replace it")
        shutil.rmtree(out)
    drops: Counter = Counter()
    dropped: list[dict] = []
    kept: dict[str, list[dict]] = {s: [] for s in SPLITS}
    agreements, fidelity_before = [], []
    sources: Counter = Counter()

    for split in SPLITS:
        (out / split).mkdir(parents=True)
        for row in rows[split]:
            brand = row["brand"]
            m, shot, info, reason = measure_row(row, render / brand, src / split, args.pixels_fallback)
            if m is not None:
                a = align.align(row["design_md"], m, name=None, website=row["website"],
                                design_language=row.get("design_language"))
                if a is None:
                    reason = "target unparsable"
                elif a.stats["role_agreement"] < args.min_role_agreement:
                    reason = "redesigned (role agreement)"
                elif (fid := align.value_fidelity(a.design_md, m))["overall"] < 1.0 or not fid["front_matter_valid"]:
                    reason = f"self-check {fid}"
            if reason:
                drops[reason.split(" {")[0]] += 1
                dropped.append({"brand": brand, "split": split, "reason": reason,
                                **({"role_agreement": a.stats["role_agreement"]} if m is not None and a else {})})
                continue
            file_name = f"{brand}.png"
            shot.save(out / split / file_name, optimize=True)
            sources[m.source] += 1
            agreements.append(a.stats["role_agreement"])
            fidelity_before.append(align.value_fidelity(row["design_md"], m)["overall"])
            kept[split].append({
                "file_name": file_name,
                "brand": brand,
                "website": row["website"],
                "source": row["source"],
                "design_language": row.get("design_language"),
                "prompt": align.prompt_for(m),
                "design_md": a.design_md,
                "measured": m.model_dump_json(),
                "measure_source": m.source,
                "alignment": json.dumps(a.stats, ensure_ascii=False),
                "design_md_original": row["design_md"],
                "render_url": info.get("url"),
                "rendered_at": info.get("rendered_at"),
                "render_note": info.get("fallback") or info.get("note"),
            })
            print(f"{split:5} {m.source:6} {brand:28} roles {a.stats['role_agreement']:.2f} "
                  f"colours {a.stats['matched_colors']}/{a.stats['target_colors']} body hex "
                  f"{a.stats['body_hex_snapped']}/{a.stats['body_hex_snapped'] + a.stats['unmatched_body_hex']}")
        with (out / split / "metadata.jsonl").open("w", encoding="utf-8") as f:
            for r in kept[split]:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    report = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": args.source,
        "source_revision": revision,
        "rows_in": {s: len(rows[s]) for s in SPLITS},
        "rows_out": {s: len(kept[s]) for s in SPLITS},
        "measure_source": dict(sources),
        "dropped": dict(drops),
        "min_role_agreement": args.min_role_agreement,
        "match_de": align.MATCH_DE,
        "role_agreement_median": round(statistics.median(agreements), 3) if agreements else None,
        "original_target_fidelity_mean": round(statistics.mean(fidelity_before), 4) if fidelity_before else None,
        "aligned_target_fidelity": 1.0,
        "dropped_rows": dropped,
    }
    (out / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    (out / "README.md").write_text(card(report), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "dropped_rows"}, indent=1))

    if args.push:
        from huggingface_hub import HfApi

        api = HfApi()
        api.create_repo(args.push, repo_type="dataset", private=True, exist_ok=True)
        api.upload_folder(folder_path=str(out), repo_id=args.push, repo_type="dataset",
                          commit_message="Measured JSON inputs, targets aligned to measured values")
        print(f"pushed to https://huggingface.co/datasets/{args.push} (private)")
    return 0


def card(r: dict) -> str:
    drops = "\n".join(f"| {k} | {v} |" for k, v in sorted(r["dropped"].items(), key=lambda kv: -kv[1])) or "| (none) | 0 |"
    return f"""---
license: other
license_name: mixed-third-party-see-card
language: [en]
pretty_name: Website screenshot + Measured JSON to DESIGN.md
task_categories: [image-text-to-text]
tags: [design-md, design-systems, ui, web-design, screenshots, vision-language]
size_categories: [n<1K]
---

# Website screenshot + Measured JSON -> DESIGN.md

The {sum(r['rows_in'].values())} pairs of [{r['source']}](https://huggingface.co/datasets/{r['source']}) (revision
`{r['source_revision']}`), rebuilt so the model **copies measured values** and only writes the taste
(JUSTCREATE build spec §3.14, Phase 14).

| split | rows in | rows out |
|---|---|---|
| train | {r['rows_in']['train']} | {r['rows_out']['train']} |
| test (held out by brand, as in the source) | {r['rows_in']['test']} | {r['rows_out']['test']} |

Measured from: {', '.join(f'{k} {v}' for k, v in r['measure_source'].items()) or 'none'}.

## How it was built
1. Each site re-rendered with Playwright/Chromium (1280x800 viewport, device pixel ratio 1, consent banners
   dismissed, top of the full page up to 2000 px, resized to {WIDTH} px wide).
2. The JUSTCREATE extension's DOM measure tools (`apps/extension/lib/measure/dom.ts`, scope `page`) run on the
   live page: computed colours by role, the font each role really renders, radii and spacing scales.
   Converted with the worker's `measure.from_dom` to the Measured JSON the worker uses at inference.
3. `prompt` = one instruction + the worker's `measure.prompt_block()` (identical to inference).
4. `design_md` = the source DESIGN.md with a canonical front matter built from the measured values: colour
   roles, the source's tokens whose colour was found on the page (within ΔE76 {r['match_de']}, snapped to the
   measured hex; the rest dropped), measured typography roles, rounded and spacing scales. Hex codes and font
   family names in the prose are snapped the same way; the prose is otherwise the source's.
5. Rows dropped when the site was blocked or failed to render, or when the source DESIGN.md does not know the
   page's main colours (canvas/ink/cta agreement < {r['min_role_agreement']}: the site was redesigned since).

Every kept target scores 1.0 on value fidelity (measured values present in its front matter); the source
targets scored {r['original_target_fidelity_mean']} on average against the same measurements.

## Fields
`file_name`, `brand`, `website`, `source`, `design_language`, `prompt`, `design_md` (aligned target),
`measured` (Measured JSON), `measure_source` (dom | pixels), `alignment` (per-row stats: colour and role
agreement, snapped/unmatched hexes in prose, font renames), `design_md_original`, `render_url`,
`rendered_at`, `render_note`.

## Dropped
| reason | rows |
|---|---|
{drops}

Per-row reasons in `report.json`.

## Limitations
- Prose is still a third-party write-up: sizes and radii mentioned in prose are not rewritten (only hexes and
  font families are), and hexes in prose with no measured counterpart are left as written (counted in
  `alignment.unmatched_body_hex`).
- Fonts are what Chromium on the build machine rendered: sites that use `system-ui` read as the build OS's
  system font.
- Colours come from the first screen at save time (the extension's `page` scope).

## Licensing and rights
As the source: screenshots show third-party websites; the DESIGN.md texts come from shadcn.io and
webdesignhot.com, whose reuse terms were not verified. Research / personal use only.
"""


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sites", help="write the site list for render_sites.mjs")
    s.add_argument("--source", default=SOURCE_REPO)
    s.add_argument("--out", default=str(HERE / "out" / "sites.json"))
    b = sub.add_parser("build", help="measured inputs + aligned targets → a new dataset folder")
    b.add_argument("--source", default=SOURCE_REPO)
    b.add_argument("--render", default=str(HERE / "out" / "render"))
    b.add_argument("--out", default=str(HERE / "out" / "dataset"))
    b.add_argument("--min-role-agreement", type=float, default=MIN_ROLE_AGREEMENT)
    b.add_argument("--pixels-fallback", action="store_true", help="measure blocked sites from the old screenshot's pixels")
    b.add_argument("--overwrite", action="store_true")
    b.add_argument("--push", metavar="REPO", help="upload to this Hub dataset repo (created private)")
    args = p.parse_args()
    if args.cmd == "sites":
        src, _ = resolve_source(args.source)
        print(f"{write_sites(load_rows(src), Path(args.out))} sites → {args.out}")
        return 0
    return build(args)


if __name__ == "__main__":
    raise SystemExit(main())
