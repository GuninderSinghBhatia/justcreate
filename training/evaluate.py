"""Evaluate a DESIGN.md model on the test split (spec §5 Phase 15): generate, then score with metrics.py.

    $PY training/evaluate.py generate --name v4 --adapter D:/jc-train/v4/adapter [--limit N]
    $PY training/evaluate.py generate --name v3 --adapter guninder07/justcreate-designmd-qwen3.5-4b-v3-lora
    $PY training/evaluate.py generate --name base --adapter none
    $PY training/evaluate.py score --name v4          # (re)scores outputs.jsonl, no GPU needed
    $PY training/evaluate.py compare base v3 v4       # markdown table → out/eval/compare.md
    $PY training/evaluate.py score --name v3 --repair # → metrics.repaired.json; compare as "v3:repaired"
    $PY training/evaluate.py generate --name v3-rp105 --adapter guninder07/justcreate-designmd-qwen3.5-4b-v3-lora \
        --repetition-penalty 1.05 --rows-cut-off-in v3      # only the rows v3 ran to the cap, with a penalty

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

    torch.cuda.set_per_process_memory_fraction(a.vram_fraction)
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
    if a.rows_cut_off_in:
        cut = {json.loads(line)["brand"] for line in (EVAL / a.rows_cut_off_in / "outputs.jsonl").open(encoding="utf-8")
               if line.strip() and json.loads(line)["cut_off"]}
        rows = [r for r in rows if r["brand"] in cut]
    sample = a.temperature > 0
    config = {"model": a.adapter, "base": a.base, "split": a.split, "max_side": a.max_side,
              "max_new_tokens": a.max_new_tokens, "do_sample": sample, "temperature": a.temperature if sample else None,
              "repetition_penalty": a.repetition_penalty, "thinking": False, "rows_cut_off_in": a.rows_cut_off_in}
    if a.batch_size > 1:
        config["batch_size"] = a.batch_size  # latency_s is then the batch's wall time, not one row's
    (out_dir / "config.json").write_text(json.dumps(config, indent=1), encoding="utf-8")
    proc.tokenizer.padding_side = "left"
    pad = proc.tokenizer.pad_token_id
    todo = [(i, r) for i, r in enumerate(rows) if r["brand"] not in done]
    bs = a.batch_size
    while todo:
        batch = todo[:bs]
        msgs = [sft_data.messages(r, a.dataset / a.split, max_side=a.max_side, with_answer=False) for _, r in batch]
        texts = [proc.apply_chat_template(m, add_generation_prompt=True, tokenize=False, enable_thinking=False)
                 for m in msgs]
        images = [m[0]["content"][0]["image"] for m in msgs]
        inputs = proc(text=texts, images=images, padding=True, return_tensors="pt").to("cuda")
        torch.cuda.synchronize()
        t0 = time.time()
        try:
            with torch.inference_mode():
                extra = {"temperature": a.temperature} if sample else {}
                gen = model.generate(**inputs, max_new_tokens=a.max_new_tokens, do_sample=sample,
                                     repetition_penalty=a.repetition_penalty, eos_token_id=eos, pad_token_id=pad,
                                     use_cache=True, **extra)
        except torch.OutOfMemoryError:
            del inputs
            torch.cuda.empty_cache()
            if bs == 1:
                raise
            bs = max(1, bs // 2)
            print(f"out of memory: batch size → {bs}", flush=True)
            continue
        torch.cuda.synchronize()
        latency = time.time() - t0
        n_in = inputs["input_ids"].shape[1]
        for k, (i, row) in enumerate(batch):
            new = gen[k, n_in:].tolist()
            ends = [j for j, t in enumerate(new) if t in eos]
            cut_off = not ends
            new = new if cut_off else new[: ends[0] + 1]
            output = proc.tokenizer.decode(new, skip_special_tokens=True).strip()
            rec = {"brand": row["brand"], "output": output, "output_tokens": len(new), "latency_s": round(latency, 2),
                   "cut_off": cut_off, "input_tokens": int(inputs["attention_mask"][k].sum())}
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            print(f"[{i + 1}/{len(rows)}] {row['brand']}: {len(new)} tok, {latency:.0f}s"
                  f"{' CUT OFF' if cut_off else ''}{f' (batch {len(batch)})' if len(batch) > 1 else ''}", flush=True)
        todo = todo[len(batch):]
        del gen, inputs
        torch.cuda.empty_cache()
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
                          output_tokens=rec["output_tokens"], repaired=getattr(a, "repair", False))
        per_row.append({"brand": rec["brand"], **s})
    summary = metrics.summarize(per_row)
    config = json.loads((out_dir / "config.json").read_text(encoding="utf-8")) if (out_dir / "config.json").exists() else {}
    name = "metrics.repaired.json" if getattr(a, "repair", False) else "metrics.json"
    (out_dir / name).write_text(json.dumps({"config": config, "metrics": summary, "rows": per_row}, indent=1),
                                          encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return summary


def compare(a) -> None:
    def load(n: str) -> dict:  # "v3" or "v3:repaired"
        run, _, kind = n.partition(":")
        return json.loads((EVAL / run / f"metrics{'.' + kind if kind else ''}.json").read_text(encoding="utf-8"))["metrics"]

    runs = {n: load(n) for n in a.names}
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
            p.add_argument("--repetition-penalty", type=float, default=1.0)
            p.add_argument("--temperature", type=float, default=0.0, help="0 = greedy")
            p.add_argument("--rows-cut-off-in", help="only the rows this earlier run ran to max_new_tokens")
            p.add_argument("--batch-size", type=int, default=1, help="rows per generate call (halves on OOM)")
            p.add_argument("--vram-fraction", type=float, default=0.9, help="cap on this process's share of VRAM")
        if name == "score":
            p.add_argument("--repair", action="store_true",
                           help="score metrics.repair(output): fence / missing --- / unindented block scalar fixed")
    c = sub.add_parser("compare")
    c.add_argument("names", nargs="+")
    a = ap.parse_args()
    {"generate": generate, "score": score, "compare": compare}[a.cmd](a)


if __name__ == "__main__":
    main()
