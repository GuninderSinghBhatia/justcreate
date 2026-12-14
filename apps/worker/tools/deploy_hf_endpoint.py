"""Deploy the fine-tuned model as a Hugging Face Inference Endpoint (COLOR_FONT_TOOLS.md §18.2).

    cd apps/worker
    uv run --group dataset python tools/deploy_hf_endpoint.py                  # dry run: prints the request
    uv run --group dataset python tools/deploy_hf_endpoint.py --list-hardware  # valid vendor/region/instance sets
    uv run --group dataset python tools/deploy_hf_endpoint.py --apply          # creates it (billed while running)
    uv run --group dataset python tools/deploy_hf_endpoint.py --status         # state + the env lines to set

vLLM serves the merged model behind an OpenAI-compatible /v1/chat/completions, which is what the gateway
(apps/gateway, HF_BASE_URL there) and the worker's `hf` provider speak. Choices, each overridable:

- GPU: one NVIDIA L4 (24 GB). The 4B model in bf16 is ~9 GB; the T4 used for the eval (366 s a reply) has
  no bf16 and is several times slower.
- Scale to zero after 15 idle minutes, so it costs nothing at rest. The first call after that waits for a
  cold start: the worker's start-up ping waits HF_WARMUP_SECONDS (300) and the board shows "warming up".
- --max-model-len 16384: prompt (~1k image tokens + ~1.5k text) plus up to 8192 output tokens
  (HF_MAX_TOKENS; the gateway clamps there too) fits, above the 6000-token cap that cut earlier runs off.
- Prefix caching on: every request starts with the same instruction text.
- One image per request, as in training. Thinking stays off per request (chat_template_kwargs).

Uses your Hugging Face login (`hf auth login`); the token is never printed. The repo is private: the
endpoint reads it with the owner's access.
"""

from __future__ import annotations

import argparse
import json
import sys

REPO = "guninder07/justcreate-designmd-qwen3.5-4b-v3"
NAME = "justcreate-designmd-v3"


def request(a) -> dict:
    args = ["--served-model-name", a.repo, "--max-model-len", str(a.max_model_len), "--enable-prefix-caching",
            "--limit-mm-per-prompt", json.dumps({"image": 1}), "--max-num-seqs", str(a.max_num_seqs)]
    return {
        "name": a.name, "repository": a.repo, "revision": a.revision, "framework": "pytorch", "task": "text-generation",
        "accelerator": "gpu", "vendor": a.vendor, "region": a.region, "instance_type": a.instance_type,
        "instance_size": a.instance_size, "min_replica": 0, "max_replica": 1, "scale_to_zero_timeout": a.scale_to_zero,
        "custom_image": {"vLLM": {"url": a.image, "port": 8000, "health_route": "/health"}},
        "container_args": args, "type": a.type,
    }


def env_lines(url: str, repo: str) -> str:
    return (f"# Gateway (apps/gateway/.env), which holds the key:\nHF_BASE_URL={url.rstrip('/')}/v1\nHF_MODEL={repo}\n"
            "HF_API_KEY=<a fine-grained HF token with Inference Endpoints access>\n\n"
            "# Worker / desktop app (key in the keychain: python -m worker keys set HF_API_KEY):\n"
            "LLM_PROVIDER=hf\nHF_BASE_URL=https://<your gateway>/v1\nHF_MODEL=" + repo + "\nHF_IMAGES=1\n"
            "HF_WARMUP_SECONDS=300\n# then: python -m worker hf-check")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--name", default=NAME)
    p.add_argument("--repo", default=REPO, help="the merged model (not the LoRA adapter)")
    p.add_argument("--revision", default=None, help="pin a commit of the model repo")
    p.add_argument("--vendor", default="aws")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--instance-type", default="nvidia-l4")
    p.add_argument("--instance-size", default="x1")
    p.add_argument("--scale-to-zero", type=int, default=15, help="idle minutes before it scales to zero")
    p.add_argument("--image", default="vllm/vllm-openai:latest", help="pin a version that supports Qwen3.5")
    p.add_argument("--max-model-len", type=int, default=16384)
    p.add_argument("--max-num-seqs", type=int, default=8)
    p.add_argument("--type", default="authenticated", choices=("authenticated", "protected", "private", "public"))
    p.add_argument("--apply", action="store_true", help="create the endpoint (billed while it runs)")
    p.add_argument("--status", action="store_true", help="show the endpoint's state and URL")
    p.add_argument("--list-hardware", action="store_true")
    a = p.parse_args()

    from huggingface_hub import HfApi

    api = HfApi()
    if a.list_hardware:
        for hw in api.list_inference_endpoints_hardware():
            print(hw)
        return 0
    if a.status:
        ep = api.get_inference_endpoint(a.name)
        print(f"{ep.name}: {ep.status}  url={ep.url}  model={ep.repository}@{ep.revision}")
        if ep.url:
            print("\n" + env_lines(ep.url, a.repo))
        return 0
    body = request(a)
    if not a.apply:
        print("Dry run. This request would be sent (add --apply to create the endpoint):\n")
        print(json.dumps(body, indent=1))
        return 0
    info = api.model_info(a.repo)  # fails early on a wrong or inaccessible repo
    print(f"model {info.id} found ({'private' if info.private else 'public'})")
    ep = api.create_inference_endpoint(**body)
    print(f"created {ep.name}: {ep.status}. Waiting for it to start (first build takes ~10 min)…")
    ep.wait(timeout=1800, refresh_every=20)
    print(f"running at {ep.url}\n\n" + env_lines(ep.url, a.repo))
    return 0


if __name__ == "__main__":
    sys.exit(main())
