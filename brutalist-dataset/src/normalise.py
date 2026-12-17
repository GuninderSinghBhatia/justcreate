"""Stage 5: normaliser, Tier A -> Tier B.

Three backends, all driven through a local CLI so no API key is needed:
- codex (default): ChatGPT GPT-6.2-Sol through the OpenAI Codex CLI (`codex exec`) on the signed-in
  ChatGPT plan; read-only sandbox, approvals off, prompt and page on stdin.
- opencode: DeepSeek V4.1 Flash (free tier) through the OpenCode CLI. The free tier only
  serves opencode's own built-in agent, so the rewrite rules go in the message and the page is attached.
- claude: Claude Sonnet through the Claude Code CLI (`claude -p --model sonnet`) on the signed-in Claude
  subscription. ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are removed from the child environment so a
  key set later can never be billed by accident.

    python -m src.normalise --scope pilot                     # pilot sites that survived stage 3
    python -m src.normalise --sample 20                       # pilot pages + seeded random fill up to 20
    python -m src.normalise --scope all --workers 2           # everything, on DeepSeek
    python -m src.normalise --scope all --backend claude --cap-usd 80

A run stops cleanly when the backend reports a usage limit; rerun the same command to continue.
Resumable and cached: the result for (backend, prompt version, model, Tier A bytes) is stored under
data/normalise_cache/<sha256>.json and never requested twice. Every call is appended to data/cost.log.
Output: data/tierB/<domain>.html, data/normalise_report.jsonl.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from src.common import DATA, State, now_iso, select_rows

STAGE = "normalise"
MODEL = "sonnet"            # Claude Code alias; resolves to claude-sonnet-5-5 today
EFFORT = "medium"
PROMPT_VERSION = "v1"
CALL_TIMEOUT_S = 600
BACKENDS = ("codex", "opencode", "claude")
CODEX_MODEL = "gpt-6.2-sol"            # ChatGPT plan via the Codex CLI (was gpt-6-luna; Sol is more faithful)
OPENCODE_MODEL = "opencode/deepseek-v4.1-flash-free"
OPENCODE_EXE = os.path.expandvars(r"%LOCALAPPDATA%\Programs\ai.opencode.desktop\resources\opencode-cli.exe")
TIERA, TIERB, CACHE = DATA / "tierA", DATA / "tierB", DATA / "normalise_cache"
COST_LOG = DATA / "cost.log"

SYSTEM_PROMPT = """You rewrite a scraped brutalist web page into a compact training example.

Input: one cleaned HTML page (CSS in a <style> block) from a site listed on brutalistwebsites.com.
Output: ONE self-contained HTML file that keeps the page's design and replaces its content.

Keep the design exactly as rough as it is:
- Same layout structure: the grid or the lack of one, column counts, alignment, asymmetry, overlaps,
  sticky/fixed elements, section order, density.
- Same typography decisions: relative sizes (huge or tiny type stays huge or tiny), weights, case,
  letter-spacing, line-height, monospace/serif/system choices.
- Same colours, borders, outlines, shadows, backgrounds and blend modes.
- Keep deliberate ugliness, default browser styling, raw tables, odd interactions.
- Do NOT polish it. No rounded corners, soft shadows, gradients, cards, pill badges or extra spacing
  unless the original has them. Do not modernise, centre or tidy anything the original leaves raw.

Make it self-contained:
- No external requests at all: no <link>, no @import, no web fonts, no CDNs, no external scripts,
  no remote images, no url(http...). No <base> tag.
- Fonts: map each web font to the closest local stack, e.g. Helvetica, Arial, sans-serif /
  "Times New Roman", Times, serif / Georgia, serif / "Courier New", Courier, monospace /
  system-ui, sans-serif / monospace / serif / sans-serif.
- Images and video become placeholder blocks with the same size and position (a div with a flat fill,
  a border or a simple pattern) or a small inline SVG. Keep aspect ratios.
- JavaScript only if the look or a characteristic interaction depends on it (e.g. a cursor effect,
  a toggle, a marquee). Keep it short, vanilla, inline, no network calls. Otherwise no JS.

Replace the content:
- Generic placeholder copy that fits the page's purpose (portfolio, studio, shop, event, zine...),
  with similar lengths and rhythm. No real names, brands, emails, addresses, quotes or URLs.
  Links point to "#".
- Long repeated lists (projects, posts, rows) shrink to 3-8 items that show the pattern.

Size: aim for 2,000-6,000 tokens of output. Drop CSS that no element uses. Keep only one viewport meta.

Respond with the HTML document only, starting with <!doctype html>. No markdown fences, no commentary."""

EXTERNAL_RE = re.compile(r"""(?:src|href|action|poster)\s*=\s*["']?\s*(?:https?:)?//|url\(\s*["']?\s*(?:https?:)?//|@import|<link\b""", re.I)
LIMIT_RE = re.compile(r"usage limit|limit reached|hit your (?:session )?limit|session limit|rate limit|out of (?:extra )?usage|too many requests|quota", re.I)

_log_lock = threading.Lock()


class UsageLimitHit(Exception):
    pass


def cache_key(tier_a_html: str, backend: str = "claude") -> str:
    model = {"opencode": OPENCODE_MODEL, "codex": CODEX_MODEL}.get(backend, MODEL)
    head = f"{PROMPT_VERSION}\n{MODEL}\n{EFFORT}\n" if backend == "claude" else f"{backend}\n{PROMPT_VERSION}\n{model}\n"
    return hashlib.sha256(f"{head}{SYSTEM_PROMPT}\n".encode() + tier_a_html.encode("utf-8")).hexdigest()


def extract_html(text: str) -> str | None:
    """The model's reply minus any fences or chatter; None if there is no document in it."""
    text = re.sub(r"^```(?:html)?\s*|\s*```\s*$", "", text.strip(), flags=re.I)
    m = re.search(r"<!doctype html|<html", text, re.I)
    if not m:
        return None
    end = text.lower().rfind("</html>")
    return text[m.start(): end + 7 if end != -1 else len(text)].strip() + "\n"


def child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def call_claude(page_html: str) -> dict:
    """One headless call. Returns the CLI's JSON result (result text, usage, total_cost_usd...)."""
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude CLI not found on PATH")
    workdir = DATA / "normalise_cwd"           # empty folder, so no project files or CLAUDE.md load
    workdir.mkdir(exist_ok=True)
    cmd = [exe, "-p", "--model", MODEL, "--effort", EFFORT, "--output-format", "json",
           "--system-prompt", SYSTEM_PROMPT, "--tools", "", "--no-session-persistence",
           "--strict-mcp-config", "--setting-sources", ""]
    proc = subprocess.run(cmd, input="Rewrite this page:\n\n" + page_html, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=CALL_TIMEOUT_S, cwd=workdir, env=child_env())
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        msg = (proc.stdout + proc.stderr).strip()[:500]
        if LIMIT_RE.search(msg):
            raise UsageLimitHit(msg)
        raise RuntimeError(f"CLI exit {proc.returncode}: {msg}")
    if out.get("is_error"):
        if LIMIT_RE.search(str(out.get("result", ""))):
            raise UsageLimitHit(str(out.get("result"))[:300])
        raise RuntimeError(f"CLI error: {str(out.get('result'))[:300]}")
    return out


def parse_opencode_events(stdout: str) -> dict:
    """Turn `opencode run --format json` event lines into the same shape call_claude returns."""
    text, tokens, cost, tool_calls, error = "", {}, 0.0, 0, None
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text":
            text += part.get("text", "")
        elif ev.get("type") == "step_finish":
            t = part.get("tokens") or {}
            for k in ("input", "output", "reasoning"):
                tokens[k] = tokens.get(k, 0) + t.get(k, 0)
            tokens["cache_read"] = tokens.get("cache_read", 0) + (t.get("cache") or {}).get("read", 0)
            cost += part.get("cost") or 0.0
        elif ev.get("type") == "error":
            error = (ev.get("error") or {}).get("message") or json.dumps(ev.get("error"))[:300]
        elif ev.get("type") not in ("step_start",):
            tool_calls += 1
    if error and not text:
        if LIMIT_RE.search(error):
            raise UsageLimitHit(error)
        raise RuntimeError(f"opencode error: {error}")
    return {"result": text, "total_cost_usd": cost, "backend": "opencode", "tool_calls": tool_calls,
            "modelUsage": {OPENCODE_MODEL: {}},
            "usage": {"input_tokens": tokens.get("input", 0), "cache_read_input_tokens": tokens.get("cache_read", 0),
                      "cache_creation_input_tokens": 0, "output_tokens": tokens.get("output", 0) + tokens.get("reasoning", 0),
                      "output_tokens_details": {"thinking_tokens": tokens.get("reasoning", 0)}}}


def call_opencode(page_html: str, domain: str) -> dict:
    """One `opencode run`; the rewrite rules and the page go in on stdin (no attachment, no file reads)."""
    if not os.path.exists(OPENCODE_EXE):
        raise RuntimeError(f"opencode CLI not found at {OPENCODE_EXE}")
    workdir = DATA / "opencode_cwd"            # empty folder; the agent is told not to use tools
    workdir.mkdir(exist_ok=True)
    msg = (SYSTEM_PROMPT + "\n\nRewrite the page below following these rules. Do not use any tools and do not "
           "create or edit files: reply with the HTML document only.\n\n" + page_html)
    cmd = [OPENCODE_EXE, "run", "-m", OPENCODE_MODEL, "--format", "json", "--archived"]
    started = time.monotonic()
    proc = subprocess.run(cmd, input=msg, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=CALL_TIMEOUT_S, cwd=workdir)
    out = parse_opencode_events(proc.stdout)
    if not out["result"] and proc.returncode:
        raise RuntimeError(f"opencode exit {proc.returncode}: {(proc.stderr or '').strip()[:300]}")
    out["duration_ms"] = int((time.monotonic() - started) * 1000)
    return out


def call_codex(page_html: str, domain: str, *, message: str | None = None) -> dict:
    """One `codex exec` on the ChatGPT plan: read-only sandbox, no approvals, prompt and page on stdin."""
    exe = shutil.which("codex")
    if not exe:
        raise RuntimeError("codex CLI not found on PATH")
    workdir = DATA / "codex_cwd"
    workdir.mkdir(exist_ok=True)
    last = workdir / f"last_{domain}.txt"
    msg = (SYSTEM_PROMPT + "\n\nRewrite the page below following these rules. Do not run commands or edit files: "
           "reply with the HTML document only.\n\n" + page_html)
    if message is not None:
        msg = message
    cmd = [exe, "exec", "-m", CODEX_MODEL, "--skip-git-repo-check", "--sandbox", "read-only", "--ephemeral",
           "--json", "-o", str(last), "-c", 'approval_policy="never"', "-"]
    started = time.monotonic()
    proc = subprocess.run(cmd, input=msg, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=CALL_TIMEOUT_S, cwd=workdir)
    usage, error, tool_calls = {}, None, 0
    for line in proc.stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "turn.completed":
            usage = ev.get("usage") or {}
        elif ev.get("type") in ("turn.failed", "error"):
            error = (ev.get("error") or {}).get("message") or ev.get("message")
        elif ev.get("type") == "item.completed" and (ev.get("item") or {}).get("type") in ("command_execution", "file_change", "mcp_tool_call"):
            tool_calls += 1
    text = last.read_text(encoding="utf-8", errors="replace") if last.exists() else ""
    last.unlink(missing_ok=True)
    if error and not text:
        if LIMIT_RE.search(error):
            raise UsageLimitHit(error)
        raise RuntimeError(f"codex error: {error[:300]}")
    if not text and proc.returncode:
        raise RuntimeError(f"codex exit {proc.returncode}: {(proc.stderr or '').strip()[-300:]}")
    return {"result": text, "total_cost_usd": 0.0, "backend": "codex", "tool_calls": tool_calls,
            "modelUsage": {CODEX_MODEL: {}}, "duration_ms": int((time.monotonic() - started) * 1000),
            "usage": {"input_tokens": usage.get("input_tokens", 0) - usage.get("cached_input_tokens", 0),
                      "cache_read_input_tokens": usage.get("cached_input_tokens", 0), "cache_creation_input_tokens": 0,
                      "output_tokens": usage.get("output_tokens", 0) + usage.get("reasoning_output_tokens", 0),
                      "output_tokens_details": {"thinking_tokens": usage.get("reasoning_output_tokens", 0)}}}


def spent_usd() -> float:
    if not COST_LOG.exists():
        return 0.0
    total = 0.0
    for line in COST_LOG.read_text(encoding="utf-8").splitlines():
        try:
            total += json.loads(line).get("usd_api_equiv", 0.0)
        except json.JSONDecodeError:
            pass
    return total


def log_cost(domain: str, res: dict) -> None:
    u = res.get("usage") or {}
    rec = {"t": now_iso(), "stage": STAGE, "site": domain, "model": next(iter(res.get("modelUsage") or {}), MODEL),
           "input_tokens": u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
           "output_tokens": u.get("output_tokens", 0),
           "thinking_tokens": (u.get("output_tokens_details") or {}).get("thinking_tokens", 0),
           "usd_api_equiv": res.get("total_cost_usd", 0.0), "duration_ms": res.get("duration_ms")}
    with _log_lock, open(COST_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def normalise_one(domain: str, backend: str = "codex") -> dict:
    src = (TIERA / f"{domain}.html").read_text(encoding="utf-8")
    key = cache_key(src, backend)
    cached = CACHE / f"{key}.json"
    if cached.exists():
        res, from_cache = json.loads(cached.read_text(encoding="utf-8")), True
    else:
        res = {"opencode": lambda: call_opencode(src, domain), "codex": lambda: call_codex(src, domain),
               "claude": lambda: call_claude(src)}[backend]()
        from_cache = False
        cached.write_text(json.dumps(res), encoding="utf-8")
        log_cost(domain, res)
    html = extract_html(res.get("result", ""))
    u = res.get("usage") or {}
    row = {"domain": domain, "backend": backend, "model": next(iter(res.get("modelUsage") or {}), MODEL),
           "tool_calls": res.get("tool_calls", 0),
           "cache_key": key, "from_cache": from_cache, "tierA_bytes": len(src.encode()),
           "output_tokens": u.get("output_tokens", 0),
           "thinking_tokens": (u.get("output_tokens_details") or {}).get("thinking_tokens", 0),
           "usd_api_equiv": res.get("total_cost_usd", 0.0)}
    if html is None:
        return {**row, "status": "no_html"}
    (TIERB / f"{domain}.html").write_text(html, encoding="utf-8")
    ext = EXTERNAL_RE.findall(html)
    return {**row, "status": "ok", "tierB_bytes": len(html.encode()), "external_refs": len(ext)}


def import_written(source: str) -> int:
    """Mark Tier B files written by an outside tool (e.g. Freebuff, see freebuff/TASK.md) as done."""
    state, n = State(), 0
    with open(DATA / "normalise_report.jsonl", "a", encoding="utf-8") as report:
        for path in sorted(TIERB.glob("*.html")):
            domain = path.stem
            if state.get(STAGE, domain) == "ok" or not (TIERA / f"{domain}.html").exists():
                continue
            html = extract_html(path.read_text(encoding="utf-8", errors="replace"))
            if html is None:
                row = {"domain": domain, "backend": source, "status": "no_html"}
            else:
                path.write_text(html, encoding="utf-8")
                row = {"domain": domain, "backend": source, "status": "ok", "tierB_bytes": len(html.encode()),
                       "external_refs": len(EXTERNAL_RE.findall(html))}
                n += 1
            state.set(STAGE, domain, row["status"], json.dumps({"backend": source, "tierB_bytes": row.get("tierB_bytes")}))
            report.write(json.dumps({"t": now_iso(), **row}) + "\n")
    return n


def sample_rows(n: int) -> list[dict]:
    """Pilot pages that have Tier A, topped up with a seeded random pick of other Tier A pages."""
    have = {p.stem for p in TIERA.glob("*.html")}
    pilot = [r for r in select_rows("pilot") if r["domain"] in have]
    pilot_set = {r["domain"] for r in pilot}
    rest = sorted(r["domain"] for r in select_rows("all") if r["domain"] in have and r["domain"] not in pilot_set)
    extra = random.Random(42).sample(rest, max(0, n - len(pilot)))
    return pilot + [{"domain": d} for d in extra]


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scope", default="pilot", help="pilot | all | comma-separated domains")
    ap.add_argument("--sample", type=int, help="pilot pages plus a seeded random fill up to N")
    ap.add_argument("--cap-usd", type=float, default=5.0, help="stop at this API-equivalent spend (cost.log total)")
    ap.add_argument("--backend", choices=BACKENDS, default="codex")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--redo", action="store_true", help="re-run sites already marked ok (cache still applies)")
    ap.add_argument("--import-written", metavar="SOURCE", help="mark Tier B files written by SOURCE (e.g. freebuff) as done, then exit")
    args = ap.parse_args()
    if args.import_written:
        print(f"imported {import_written(args.import_written)} pages from {args.import_written}")
        return
    TIERB.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    state = State()
    rows = sample_rows(args.sample) if args.sample else select_rows(args.scope)
    todo = [r["domain"] for r in rows if (TIERA / f"{r['domain']}.html").exists()
            and (args.redo or state.get(STAGE, r["domain"]) != "ok")]
    print(f"backend {args.backend}: {len(todo)} pages to normalise; spent so far ${spent_usd():.2f} (API-equivalent), cap ${args.cap_usd:.2f}")
    stop = threading.Event()
    streak = [0]                                   # consecutive errors; 5 in a row means the backend is broken
    report = open(DATA / "normalise_report.jsonl", "a", encoding="utf-8")

    def work(domain: str):
        if stop.is_set():
            return
        if spent_usd() >= args.cap_usd:
            stop.set(); print("cap reached, stopping"); return
        try:
            row = normalise_one(domain, args.backend)
        except UsageLimitHit as e:
            stop.set(); print(f"usage limit hit, stopping: {e}"); return
        except Exception as e:  # noqa: BLE001 - one bad page must not stop the run
            row = {"domain": domain, "status": "error", "detail": str(e)[:300]}
        with _log_lock:
            streak[0] = streak[0] + 1 if row["status"] == "error" else 0
            if streak[0] >= 5 and not stop.is_set():
                stop.set(); print(f"5 errors in a row, stopping: {row.get('detail')}")
        with _log_lock:
            state.set(STAGE, domain, row["status"], json.dumps({k: row.get(k) for k in ("output_tokens", "tierB_bytes", "detail")}))
        with _log_lock:
            report.write(json.dumps({"t": now_iso(), **row}) + "\n"); report.flush()
            print(f"{row['status']:<7} {domain:<28} out {row.get('output_tokens', '-'):>6} tok  "
                  f"think {row.get('thinking_tokens', '-'):>5}  ${row.get('usd_api_equiv', 0):.3f}  "
                  f"{'(cached)' if row.get('from_cache') else ''}{' ext-refs ' + str(row['external_refs']) if row.get('external_refs') else ''}"
                  f"{' TOOLS ' + str(row['tool_calls']) if row.get('tool_calls') else ''}")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, todo))
    report.close()
    print(f"done; total spent ${spent_usd():.2f} (API-equivalent)")


if __name__ == "__main__":
    main()
