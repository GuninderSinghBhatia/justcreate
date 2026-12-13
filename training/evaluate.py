"""Evaluate a DESIGN.md model on the test split (spec §5 Phase 15): generate, then score with metrics.py.

    $PY training/evaluate.py generate --name v4 --adapter D:/jc-train/v4/adapter [--limit N]
    $PY training/evaluate.py generate --name v3 --adapter guninder07/justcreate-designmd-qwen3.5-4b-v3-lora
    $PY training/evaluate.py generate --name base --adapter none
    $PY training/evaluate.py score --name v4          # (re)scores outputs.jsonl, no GPU needed
    $PY training/evaluate.py compare base v3 v4       # markdown table → out/eval/compare.md

Every model gets the same input: the test screenshot (≤ --max-side) + the row's prompt (instruction +
Measured JSON). Greedy, no repetition penalty, thinking off. Outputs go to out/eval/<name>/outputs.jsonl
one row at a time (a stopped run resumes where it was), metrics to metrics.json.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "apps" / "worker"))
import sft_data  # noqa: E402

EVAL = HERE / "out" / "eval"
BASE = "Qwen/Qwen3.5-4B"


def generate(a) -> None:
    import unsloth  # noqa: F401
    import torch
    from unsloth import FastVisionModel

    out_dir = EVAL / a.name
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "outputs.jsonl"
    done = set()
    if path.exists():
        done = {json.loads(line)["brand"] for line in path.open(encoding="utf-8") if line.strip()}

    if a.adapter == "none":
        model, proc = FastVisionModel.from_pretrained(a.base, load_in_4bit=True)
    else:
        # The adapter's config names its base; local folders and Hub repos both load this way.
        model, proc = FastVisionModel.from_pretrained(a.adapter, load_in_4bit=True)
    FastVisionModel.for_inference(model)
    eos = [proc.tokenizer.convert_tokens_to_ids(t) for t in ("<|im_end|>", "<|endoftext|>")]

    rows = sft_data.load_rows(a.dataset, a.split, a.limit)
    config = {"model": a.adapter, "base": a.base, "split": a.split, "max_side": a.max_side,
              "max_new_tokens": a.max_new_tokens, "do_sample": False, "repetition_penalty": 1.0, "thinking": False}
    (out_dir / "config.json").write_text(json.dumps(config, indent=1), encoding="utf-8")
    for i, row in enumerate(rows):
        if row["brand"] in done:
            continue
        msgs = sft_data.messages(row, a.dataset / a.split, max_side=a.max_side, with_answer=False)
        text = proc.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False, enable_thinking=False)
        inputs = proc(text=[text], images=[msgs[0]["content"][0]["image"]], return_tensors="pt").to("cuda")
        torch.cuda.synchronize()
        t0 = time.time()
        with torch.inference_mode():
            gen = model.generate(**inputs, max_new_tokens=a.max_new_tokens, do_sample=False, repetition_penalty=1.0,
                                 eos_token_id=eos, use_cache=True)
        torch.cuda.synchronize()
        latency = time.time() - t0
        new = gen[0, inputs["input_ids"].shape[1]:].tolist()
        cut_off = not (new and new[-1] in eos)
        output = proc.tokenizer.decode(new, skip_special_tokens=True).strip()
        rec = {"brand": row["brand"], "output": output, "output_tokens": len(new), "latency_s": round(latency, 2),
               "cut_off": cut_off, "input_tokens": int(inputs["input_ids"].shape[1])}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"[{i + 1}/{len(rows)}] {row['brand']}: {len(new)} tok, {latency:.0f}s{' CUT OFF' if cut_off else ''}",
              flush=True)
    score(a)


def score(a) -> dict:
    import metrics

    out_dir = EVAL / a.name
    by_brand = {r["brand"]: r for r in sft_data.load_rows(a.dataset, a.split)}
    per_row = []
    for line in (out_dir / "outputs.jsonl").open(encoding="utf-8"):
        if not line.strip():
            continue
        rec = json.loads(line)
        s = metrics.score(rec["output"], by_brand[rec["brand"]], cut_off=rec["cut_off"], latency_s=rec["latency_s"],
                          output_tokens=rec["output_tokens"])
        per_row.append({"brand": rec["brand"], **s})
    summary = metrics.summarize(per_row)
    config = json.loads((out_dir / "config.json").read_text(encoding="utf-8")) if (out_dir / "config.json").exists() else {}
    (out_dir / "metrics.json").write_text(json.dumps({"config": config, "metrics": summary, "rows": per_row}, indent=1),
                                          encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return summary


def compare(a) -> None:
    runs = {n: json.loads((EVAL / n / "metrics.json").read_text(encoding="utf-8"))["metrics"] for n in a.names}
    table = sft_data.compare_table(runs)
    (EVAL / "compare.md").write_text(table + "\n", encoding="utf-8")
    print(table)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("generate", "score"):
        p = sub.add_parser(name)
        p.add_argument("--name", required=True)
        p.add_argument("--dataset", type=Path, default=HERE / "out" / "dataset")
        p.add_argument("--split", default="test")
        if name == "generate":
            p.add_argument("--adapter", required=True, help="adapter folder / Hub repo, or 'none' for the base model")
            p.add_argument("--base", default=BASE)
            p.add_argument("--max-side", type=int, default=768)
            p.add_argument("--max-new-tokens", type=int, default=6000)
            p.add_argument("--limit", type=int)
    c = sub.add_parser("compare")
    c.add_argument("names", nargs="+")
    a = ap.parse_args()
    {"generate": generate, "score": score, "compare": compare}[a.cmd](a)


if __name__ == "__main__":
    main()
