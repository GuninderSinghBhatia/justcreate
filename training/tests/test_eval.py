"""Retrain + evaluate (Phase 15): the metrics and the run summary, plus the pieces of evaluate.py that
need no GPU (row → chat messages, outputs file, comparison table).

    cd apps/worker && uv run --group dataset pytest ../../training/tests
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import align  # noqa: E402
import metrics  # noqa: E402
import sft_data  # noqa: E402
from test_dataset import SHADCN, dom  # noqa: E402
from worker.measure import from_dom  # noqa: E402


@pytest.fixture
def row() -> dict:
    m = from_dom(dom())
    target = align.align(SHADCN, m, design_language="editorial").design_md
    body = "\n\n".join(f"## {s}\n\nText about {s.lower()} number {i}." for i, s in enumerate(metrics.SECTIONS))
    target = target.split("---\n", 2)
    target = f"---\n{target[1]}---\n\n{body}\n"
    return {"measured": m.model_dump(), "design_language": "editorial", "design_md": target,
            "prompt": align.prompt_for(m), "file_name": "acme.png", "brand": "acme"}


def test_the_aligned_target_scores_perfectly(row):
    s = metrics.score(row["design_md"], row, latency_s=10.0, output_tokens=500)
    assert s["front_matter_valid"] and s["sections_complete"]
    assert s["value_fidelity"] == 1.0 and s["role_sensibility"] == 1.0
    # the source prose's old teal (#11aa99) was never measured: aligned targets keep such hexes, and say so
    assert s["invented_hex"] == 1 and s["invented_font"] == 0 and s["extra_colors"] == 0
    assert s["design_language_ok"] is True and s["repeat_lines"] == 0 and s["repeat_8grams"] == 0
    assert s["tokens_per_s"] == 50.0


def test_wrong_values_roles_and_inventions_are_counted(row):
    m = from_dom(dom())
    out = row["design_md"].replace('canvas: "#ffffff"', 'canvas: "#0065ff"')  # cta colour under canvas
    out = out.replace('fontFamily: "Acme Display"', 'fontFamily: "Helvetica Now"').replace("Text about layout", "Accent #abcdef here")
    s = metrics.score(out, row)
    assert s["role_sensibility"] < 1.0
    assert s["fonts_fidelity"] < 1.0 and s["invented_font"] == 1
    assert s["invented_hex"] == 2  # #abcdef (and the prose's teal) were never measured
    assert s["colors_fidelity"] < 1.0 or s["role_sensibility"] < 1.0
    assert m.colors["canvas"] == "#ffffff"


def test_no_front_matter_and_missing_sections(row):
    s = metrics.score("## Overview\n\nJust prose.", row, cut_off=True)
    assert not s["front_matter_valid"] and not s["sections_complete"]
    assert s["value_fidelity"] == 0.0 and s["role_sensibility"] == 0.0 and s["cut_off"]
    assert s["design_language"] is None and s["design_language_ok"] is False


def test_section_names_tolerate_punctuation_and_case():
    md = "\n".join(f"## {s.upper().replace(chr(39), '’')}" for s in metrics.SECTIONS)
    assert metrics.sections_complete(md)
    assert not metrics.sections_complete(md.replace("## LAYOUT", "## Grid"))


def test_repetition_measures():
    loop = "\n".join(["The hero uses a large serif headline on cream."] * 4 + ["A different, unique closing line here."])
    assert metrics.repeat_lines(loop) == pytest.approx(3 / 5)
    assert metrics.repeat_ngrams(loop) > 0.5
    assert metrics.repeat_lines("short\nlines\n") == 0.0 and metrics.repeat_ngrams("too few words") == 0.0


def test_unlabeled_rows_are_left_out_of_design_language(row):
    s = metrics.score(row["design_md"], {**row, "design_language": "unlabeled"})
    assert s["design_language_ok"] is None


def test_summary(row):
    good = metrics.score(row["design_md"], row, latency_s=10.0, output_tokens=400)
    bad = metrics.score("no front matter", row, cut_off=True, latency_s=30.0, output_tokens=4000)
    sm = metrics.summarize([good, bad])
    assert sm["n"] == 2 and sm["front_matter_valid_%"] == 50.0 and sm["cut_off_%"] == 50.0
    assert sm["value_fidelity_%"] == 50.0 and sm["value_fidelity_exact_%"] == 50.0
    assert sm["design_language_acc_%"] == 50.0 and sm["design_language_n"] == 2
    assert sm["latency_p50_s"] == 20.0 and sm["latency_p95_s"] == 30.0 and sm["output_tokens_avg"] == 2200
    assert metrics.summarize([]) == {"n": 0}


# ---------- evaluate helpers (no GPU) ----------

def test_messages_match_inference_and_image_is_resized(tmp_path, row):
    from PIL import Image

    Image.new("RGB", (768, 1200), "white").save(tmp_path / "acme.png")
    msgs = sft_data.messages(row, tmp_path, max_side=640, with_answer=True)
    user, answer = msgs
    assert user["role"] == "user" and [c["type"] for c in user["content"]] == ["image", "text"]
    assert user["content"][1]["text"] == row["prompt"]
    assert max(user["content"][0]["image"].size) == 640
    assert answer == {"role": "assistant", "content": [{"type": "text", "text": row["design_md"]}]}
    assert len(sft_data.messages(row, tmp_path, max_side=640, with_answer=False)) == 1


def test_load_rows_and_compare_table(tmp_path, row):
    split = tmp_path / "test"
    split.mkdir()
    (split / "metadata.jsonl").write_text(json.dumps(row) + "\n" + json.dumps({**row, "brand": "b"}) + "\n", encoding="utf-8")
    rows = sft_data.load_rows(tmp_path, "test")
    assert [r["brand"] for r in rows] == ["acme", "b"]
    assert [r["brand"] for r in sft_data.load_rows(tmp_path, "test", limit=1)] == ["acme"]

    table = sft_data.compare_table({"v3": {"n": 2, "value_fidelity_%": 10.0}, "v4": {"n": 2, "value_fidelity_%": 98.5}})
    assert "| value_fidelity_% | 10.0 | 98.5 |" in table and table.splitlines()[0] == "| metric | v3 | v4 |"


def _break(md: str) -> str:
    """The v3 slip: description as an unindented, `> `-quoted block scalar."""
    head, fm, body = md.split("---\n", 2)
    lines = [ln for ln in fm.split("\n") if not ln.startswith("description:")]
    lines.insert(1, "description: >-\n> A calm editorial site\n> with a warm canvas.")
    return "---\n" + "\n".join(lines) + "---\n" + body


def test_repair_fixes_unindented_block_scalar(row):
    broken = _break(row["design_md"])
    assert not metrics.score(broken, row)["front_matter_valid"]
    s = metrics.score(broken, row, repaired=True)
    assert s["repaired"] and s["front_matter_valid"] and s["value_fidelity"] == 1.0
    assert align.split(metrics.repair(broken))[0]["description"] == "A calm editorial site with a warm canvas."


def test_repair_fixes_fence_and_missing_delimiters(row):
    _, fm, body = row["design_md"].split("---\n", 2)
    fenced = "```markdown\n" + fm + body.lstrip("\n") + "```\n"
    s = metrics.score(fenced, row, repaired=True)
    assert s["repaired"] and s["front_matter_valid"] and s["sections_complete"]


def test_repair_leaves_good_and_hopeless_outputs_alone(row):
    assert metrics.repair(row["design_md"]) == row["design_md"]
    s = metrics.score(row["design_md"], row, repaired=True)
    assert s["front_matter_valid"] and not s["repaired"]
    assert metrics.repair("## Overview\n\nJust prose.") == "## Overview\n\nJust prose."
    assert not metrics.score("## Overview\n\nJust prose.", row, repaired=True)["front_matter_valid"]
