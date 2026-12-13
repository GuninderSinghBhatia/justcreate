"""Dataset rows → chat messages for evaluate.py (no GPU imports).

One user turn: the screenshot, then the row's `prompt` (instruction + Measured JSON, the block the worker
sends). `with_answer` adds the assistant turn (the aligned DESIGN.md), the shape used for training. Screenshots are 768 px wide; `max_side`
caps the longer side (tall pages cost ~900 vision tokens at 768 × 1200).
"""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image


def load_rows(dataset: Path, split: str, limit: int | None = None) -> list[dict]:
    with (dataset / split / "metadata.jsonl").open(encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    return rows[:limit] if limit else rows


def image(row: dict, split_dir: Path, max_side: int) -> Image.Image:
    im = Image.open(split_dir / row["file_name"]).convert("RGB")
    if max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    return im


def messages(row: dict, split_dir: Path, *, max_side: int, with_answer: bool) -> list[dict]:
    out = [{"role": "user", "content": [{"type": "image", "image": image(row, split_dir, max_side)},
                                        {"type": "text", "text": row["prompt"]}]}]
    if with_answer:
        out.append({"role": "assistant", "content": [{"type": "text", "text": row["design_md"]}]})
    return out


def compare_table(runs: dict[str, dict]) -> str:
    """Markdown table, one column per run, one row per metric (in the first run's order)."""
    names = list(runs)
    keys: list[str] = []
    for r in runs.values():
        keys += [k for k in r if k not in keys]
    lines = ["| metric | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    for k in keys:
        lines.append(f"| {k} | " + " | ".join(str(runs[n].get(k, "")) for n in names) + " |")
    return "\n".join(lines)
