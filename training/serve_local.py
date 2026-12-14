"""Serve the fine-tuned DESIGN.md model on this machine as an OpenAI-compatible endpoint, so the
worker can use it with LLM_PROVIDER=hf and HF_BASE_URL=http://127.0.0.1:8100/v1 (loopback http is
allowed). Loads the model the way evaluate.py does (Unsloth, 4-bit), so it fits an 8 GB GPU.

Run with the Unsloth Studio Python (it has unsloth + CUDA torch + fastapi + uvicorn):
  "%USERPROFILE%\\.unsloth\\studio\\unsloth_studio\\Scripts\\python.exe" training\\serve_local.py

One request at a time. Handles what llm._hf_post sends: a user message whose content is text or a
list of image_url (data:image/jpeg;base64) + text parts, max_tokens, temperature, repetition_penalty,
chat_template_kwargs.enable_thinking, stream. Other fields (response_format, ...) are ignored.
"""
import argparse
import base64
import io
import json
import threading
import time
import uuid

MODEL = "guninder07/justcreate-designmd-qwen3.5-4b-v3-lora"  # the best eval run (v3-rp110-full)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default=MODEL)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8100)
    p.add_argument("--vram-fraction", type=float, default=0.95)
    a = p.parse_args()

    import unsloth  # noqa: F401  (must come before transformers)
    import torch
    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse, StreamingResponse
    from PIL import Image
    from transformers import TextIteratorStreamer
    from unsloth import FastVisionModel

    torch.cuda.set_per_process_memory_fraction(a.vram_fraction)
    print(f"loading {a.model} (4-bit)...", flush=True)
    model, proc = FastVisionModel.from_pretrained(a.model, load_in_4bit=True)
    FastVisionModel.for_inference(model)
    eos = [proc.tokenizer.convert_tokens_to_ids(t) for t in ("<|im_end|>", "<|endoftext|>")]
    pad = proc.tokenizer.pad_token_id
    lock = threading.Lock()
    app = FastAPI()

    def convert(messages: list[dict]) -> tuple[list[dict], list]:
        out, images = [], []
        for m in messages:
            content = m.get("content")
            if isinstance(content, str):
                out.append({"role": m["role"], "content": [{"type": "text", "text": content}]})
                continue
            parts = []
            for part in content or []:
                if part.get("type") == "image_url":
                    url = part["image_url"]["url"]
                    img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).convert("RGB")
                    images.append(img)
                    parts.append({"type": "image", "image": img})
                elif part.get("type") == "text":
                    parts.append({"type": "text", "text": part["text"]})
            out.append({"role": m["role"], "content": parts})
        return out, images

    def prepare(body: dict):
        msgs, images = convert(body.get("messages") or [])
        thinking = bool((body.get("chat_template_kwargs") or {}).get("enable_thinking", False))
        text = proc.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False, enable_thinking=thinking)
        inputs = proc(text=[text], images=images or None, return_tensors="pt").to("cuda")
        temp = float(body.get("temperature") or 0)
        kw = dict(max_new_tokens=int(body.get("max_tokens") or 2500), do_sample=temp > 0,
                  repetition_penalty=float(body.get("repetition_penalty") or 1.0),
                  eos_token_id=eos, pad_token_id=pad, use_cache=True)
        if temp > 0:
            kw["temperature"] = temp
        return inputs, kw

    def usage(n_in: int, n_out: int) -> dict:
        return {"prompt_tokens": n_in, "completion_tokens": n_out, "total_tokens": n_in + n_out}

    @app.get("/v1/models")
    def models():
        return {"object": "list", "data": [{"id": a.model, "object": "model"}]}

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        name = body.get("model") or a.model
        rid = "chatcmpl-" + uuid.uuid4().hex[:12]

        if body.get("stream"):
            def events():
                with lock:
                    inputs, kw = prepare(body)
                    n_in = int(inputs["input_ids"].shape[1])
                    streamer = TextIteratorStreamer(proc.tokenizer, skip_prompt=True, skip_special_tokens=True)
                    holder: dict = {}

                    def run():
                        with torch.inference_mode():
                            holder["gen"] = model.generate(**inputs, streamer=streamer, **kw)

                    t = threading.Thread(target=run)
                    t0 = time.time()
                    t.start()
                    for piece in streamer:
                        if piece:
                            chunk = {"id": rid, "object": "chat.completion.chunk", "model": name,
                                     "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
                            yield f"data: {json.dumps(chunk)}\n\n"
                    t.join()
                    new = holder["gen"][0, n_in:].tolist()
                    finish = "stop" if any(x in eos for x in new) else "length"
                    print(f"{len(new)} tok in {time.time() - t0:.0f}s ({finish})", flush=True)
                    done = {"id": rid, "object": "chat.completion.chunk", "model": name,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                            "usage": usage(n_in, len(new))}
                    yield f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n"
                    del inputs
                    torch.cuda.empty_cache()
            return StreamingResponse(events(), media_type="text/event-stream")

        def run_sync():
            with lock:
                inputs, kw = prepare(body)
                n_in = int(inputs["input_ids"].shape[1])
                t0 = time.time()
                with torch.inference_mode():
                    gen = model.generate(**inputs, **kw)
                new = gen[0, n_in:].tolist()
                ends = [j for j, x in enumerate(new) if x in eos]
                finish = "length" if not ends else "stop"
                new = new if not ends else new[: ends[0]]
                text = proc.tokenizer.decode(new, skip_special_tokens=True).strip()
                print(f"{len(new)} tok in {time.time() - t0:.0f}s ({finish})", flush=True)
                del gen, inputs
                torch.cuda.empty_cache()
                return text, finish, n_in, len(new)

        import anyio
        try:
            text, finish, n_in, n_out = await anyio.to_thread.run_sync(run_sync)
        except torch.OutOfMemoryError:
            torch.cuda.empty_cache()
            return JSONResponse({"error": {"message": "out of GPU memory"}}, 503)
        return {"id": rid, "object": "chat.completion", "created": int(time.time()), "model": name,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": finish}],
                "usage": usage(n_in, n_out)}

    print(f"serving on http://{a.host}:{a.port}/v1", flush=True)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
