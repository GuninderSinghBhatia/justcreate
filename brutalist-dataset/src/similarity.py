"""Compare local screenshot pairs using JustCreate's cached OpenCLIP weights."""
import argparse
import json
import os
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"
import open_clip
import torch
from PIL import Image

DATA = Path(__file__).resolve().parents[1] / "data"


@torch.inference_mode()
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope", choices=["pilot", "all"], default="pilot")
    parser.add_argument("--weights", type=Path)
    args = parser.parse_args()
    root = Path.home() / ".cache/huggingface/hub/models--laion--CLIP-ViT-B-32-laion2B-s34B-b79K/snapshots"
    weights = args.weights or next(root.glob("*/open_clip_model.safetensors"))
    torch.set_num_threads(min(4, os.cpu_count() or 1))
    model, _, preprocess = open_clip.create_model_and_transforms("ViT-B-32", pretrained=str(weights))
    model.eval()
    rows = [json.loads(line) for line in (DATA / f"render_{args.scope}.jsonl").read_text().splitlines()]
    from src.sol_batch import EXCLUDED
    rows = [row for row in rows if row["domain"] not in EXCLUDED]
    cache = DATA / "clip_vit_b32"
    cache.mkdir(exist_ok=True)

    def vector(path):
        target = cache / (path.parent.name + "_" + path.name + ".pt")
        if target.exists() and target.stat().st_mtime >= max(path.stat().st_mtime, weights.stat().st_mtime):
            return torch.load(target, map_location="cpu", weights_only=True)
        with Image.open(path) as image:
            # Retain the first viewport and the entire page, including margins.
            height = min(image.height, round(image.width * (844/390 if "mobile" in path.name else 900/1440)))
            views = (image.crop((0, 0, image.width, height)), image)
            batch = torch.stack([preprocess(v.convert("RGB").resize((224, 224), Image.Resampling.LANCZOS))
                                 for v in views])
        result = model.encode_image(batch, normalize=True)
        torch.save(result, target)
        return result

    for size in ("desktop_1440", "mobile_390"):
        pairs = []
        for row in rows:
            domain = row["domain"]
            a = DATA / "raw" / domain / (size + ".jpg")
            b = DATA / "screenshots" / domain / (size + ".png")
            if a.exists() and b.exists() and row["status"] != "error":
                pairs.append((row, vector(a), vector(b)))
        if not pairs:
            continue
        originals = torch.stack([x[1] for x in pairs])
        for i, (row, _, generated) in enumerate(pairs):
            sims = (originals * generated).sum(-1).mean(-1)
            rank = int((sims > sims[i]).sum()) + 1
            row.setdefault("clip", {})[size] = {"cosine": round(sims[i].item(), 4), "rank": rank}
            if row["status"] == "pass" and (sims[i] < 0.65 or rank > max(3, round(len(pairs) * 0.25))):
                row["status"] = "review"
                row["review"].append(size)
    with (DATA / f"similarity_{args.scope}.jsonl").open("w", encoding="utf8") as f:
        for row in rows:
            if row["status"] == "pass" and len(row.get("clip", {})) != 2:
                row["status"] = "review"
            print(json.dumps(row), file=f)
            print(row["domain"], row["status"], [(v["cosine"], v["rank"]) for v in row.get("clip", {}).values()])


    if args.scope == 'all':
        from src.review import export
        export(rows, DATA)


if __name__ == "__main__":
    main()
