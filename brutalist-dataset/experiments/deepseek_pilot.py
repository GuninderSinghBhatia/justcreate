"""Compare DeepSeek checkpoints on the saved JustCreate briefs."""
import argparse
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SYSTEM = (
    "Create a distinctive brutalist website from the brief. Return only complete standalone HTML "
    "with inline CSS and JavaScript, a viewport meta tag, no external resources, and working "
    "requested interactions. Design for both 390px and 1440px."
)
CHECKPOINTS = {
    "1017": ("deepseek/deepseek-v4.1-flash-1017",
             "https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY"),
    "1214": ("deepseek-flash", "https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY"),
}


def renderable_html(raw):
    start = re.search(r"<(?:!doctype\s+html|html\b)", raw, re.I)
    if not start:
        return raw, False
    code = raw[start.start():]
    end = re.search(r"</html\s*>", code, re.I)
    if end:
        code = code[:end.end()]
    return code, bool(end and re.search(r"<body\b", code, re.I))


def generate(key, brief, checkpoint):
    model, endpoint, _ = CHECKPOINTS[checkpoint]
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": brief}],
        "temperature": 0.7,
        "top_p": 0.8,
        "max_tokens": 6144,
    }
    if checkpoint == "1017":
        payload["reasoning"] = {"enabled": False}
        payload["provider"] = {"require_parameters": True}
    else:
        payload["thinking"] = {"type": "disabled"}
    request = Request(endpoint, data=json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    start = time.monotonic()
    with urlopen(request, timeout=180) as response:
        data = json.load(response)
    choice = data["choices"][0]
    raw = choice["message"]["content"] or ""
    code, complete = renderable_html(raw)
    return dict(brief=brief, model=data.get("model", model), checkpoint=checkpoint, raw=raw, html=code, complete=complete,
                tokens=data["usage"]["completion_tokens"], seconds=round(time.monotonic()-start, 1),
                finish=choice["finish_reason"], usage=data["usage"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Saved Qwen baseline with the matching briefs")
    parser.add_argument("out", type=Path, help="DeepSeek results JSON")
    parser.add_argument("--briefs", nargs="+", default=["seed", "ferry"])
    parser.add_argument("--checkpoint", choices=CHECKPOINTS, default="1214")
    args = parser.parse_args()
    source = json.loads(args.source.read_text(encoding="utf-8"))
    briefs = {slug: source[slug]["brief"] for slug in args.briefs}
    key_name = CHECKPOINTS[args.checkpoint][2]
    key = os.environ.get(key_name, "").strip()
    if not key:
        raise SystemExit(f"{key_name} is missing. No requests were sent.")
    results = json.loads(args.out.read_text(encoding="utf-8")) if args.out.exists() else {}
    for slug, brief in briefs.items():
        if slug in results:
            if results[slug]["brief"] != brief or results[slug].get("checkpoint") != args.checkpoint:
                raise SystemExit(f"The saved run for {slug} differs. Choose a different output file.")
            continue
        try:
            results[slug] = generate(key, brief, args.checkpoint)
        except HTTPError as exc:
            raise SystemExit(f"DeepSeek returned HTTP {exc.code} for {slug}.") from None
        except (TimeoutError, URLError):
            raise SystemExit(f"DeepSeek connection timed out or failed for {slug}.") from None
        args.out.parent.mkdir(parents=True, exist_ok=True)
        temp = args.out.with_suffix(".tmp")
        temp.write_text(json.dumps(results, indent=2), encoding="utf-8")
        temp.replace(args.out)
        result = results[slug]
        print(slug, result["complete"], result["tokens"], result["seconds"], flush=True)


if __name__ == "__main__":
    main()
