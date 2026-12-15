"""Settings, read from the environment, then apps/worker/.env, then apps/web/.env.local.

The web app's env file already holds the Supabase URL and secret key, so a local setup only
needs ANTHROPIC_API_KEY added to apps/worker/.env (or the shell).

The desktop app (load_settings(desktop=True)) also reads what its settings screen saved: the
non-secret choices in <JUSTCREATE_HOME>/settings.json (over the env files, under the shell's
variables) and the API keys / gateway token from the OS keychain (worker/keychain.py), used only
where no env value is set.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

PROVIDERS = ("anthropic", "groq", "gemini", "hf")
_HERE = Path(__file__).resolve()
# Repo root in the monorepo (apps/worker/worker/config.py → 3 up). In a container there is no
# monorepo, so fall back to env vars only.
ROOT = _HERE.parents[3] if len(_HERE.parents) > 3 else _HERE.parent


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


# What the settings screen may save in settings.json (never a key or token: those go to the keychain).
SETTINGS_KEYS = ("LLM_PROVIDER", "HF_BASE_URL", "HF_MODEL", "HF_IMAGES", "HF_TASKS", "GATEWAY_URL", "GATEWAY_EMAIL",
                 "CRASH_REPORTS")
SETTINGS_FILE = "settings.json"
_settings_lock = threading.Lock()
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def home_dir(env: dict[str, str] | None = None) -> Path:
    env = env if env is not None else _env()
    return Path(env.get("JUSTCREATE_HOME") or Path.home() / "JustCreate").expanduser()


def read_saved(home: Path) -> dict[str, str]:
    """settings.json: only SETTINGS_KEYS, as strings."""
    try:
        raw = json.loads((home / SETTINGS_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: value for k, v in raw.items() if k in SETTINGS_KEYS
            and isinstance(v, (str, int, bool)) and (value := str(v).strip())}


def save_settings(home: Path, values: dict[str, str | None]) -> dict[str, str]:
    """Merges `values` into settings.json (None or "" removes one); unknown names are refused."""
    unknown = set(values) - set(SETTINGS_KEYS)
    if unknown:
        raise ValueError(f"not a setting: {', '.join(sorted(unknown))}")
    with _settings_lock:
        saved = read_saved(home)
        for key, value in values.items():
            if value is not None and (value := value.strip()):
                saved[key] = value
            else:
                saved.pop(key, None)
        home.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=home, prefix=SETTINGS_FILE + ".", suffix=".tmp")
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(saved, out, indent=1, sort_keys=True)
            os.replace(tmp, home / SETTINGS_FILE)
        finally:
            tmp.unlink(missing_ok=True)
        return saved


def _env(desktop: bool = False, home: Path | None = None) -> dict[str, str]:
    merged = _read_env_file(ROOT / "apps" / "web" / ".env.local")
    merged.update(_read_env_file(ROOT / "apps" / "worker" / ".env"))
    shell = {k: v for k, v in os.environ.items() if v}
    if desktop:
        merged.update(read_saved(home if home is not None else home_dir({**merged, **shell})))
    merged.update(shell)
    if desktop:
        from . import keychain

        for name, value in keychain.secrets().items():
            merged.setdefault(name, value)
    return merged


def secure_url(url: str | None) -> bool:
    """HTTPS only, except to this machine (a local mock or gateway in development)."""
    if not url or any(c.isspace() or c in "?#\\" or ord(c) < 32 for c in url):
        return False
    try:
        parts = urlsplit(url)
        if not parts.hostname or parts.username is not None or parts.port == 0:
            return False
    except ValueError:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK)


@dataclass(frozen=True)
class Settings:
    supabase_url: str
    supabase_secret_key: str
    anthropic_api_key: str | None
    gemini_api_key: str | None
    groq_api_key: str | None
    # LLM_PROVIDER: force "anthropic" | "groq" | "gemini", or "hf": the fine-tuned model writes cluster
    # names and design.md while per-image analysis stays on the first of the others with a key.
    llm_provider: str | None
    # Per-reference tagging runs on every save, so it uses the cheap model; naming clusters
    # needs more judgement. Both overridable.
    analysis_model: str
    naming_model: str
    gemini_model: str  # per-reference analysis (one call per save: the lite model saves quota)
    gemini_naming_model: str
    groq_vision_model: str  # analysis needs to see the image
    groq_text_model: str  # naming + design.md
    clip_model: str
    clip_pretrained: str
    poll_seconds: float
    max_attempts: int
    # Hugging Face Inference Endpoint (OpenAI-compatible chat completions): HF_BASE_URL is the
    # endpoint's .../v1 URL. Defaulted so tests and older setups don't have to pass them.
    hf_base_url: str | None = None
    hf_api_key: str | None = None
    hf_model: str | None = None
    hf_images: bool = False  # HF_IMAGES=1: the endpoint's model takes images (key references for design.md)
    # Reliability layer (worker/reliability.py), around every LLM call.
    llm_max_retries: int = 4  # retries after the first try, on 429 / 5xx / timeouts only
    llm_retry_max_wait: float = 60.0  # longest single wait; a longer Retry-After fails at once (→ fallback)
    llm_connect_timeout: float = 10.0
    llm_read_timeout: float = 180.0  # writing design.md can take minutes
    breaker_failures: int = 3  # failed calls in a row that open a provider's circuit
    breaker_cooldown: float = 60.0  # seconds open before one probe call is let through
    # provider → (requests/min, tokens/min); 0 = no limit. From <PROVIDER>_RPM / <PROVIDER>_TPM.
    rate_limits: dict[str, tuple[int, int]] = field(default_factory=dict)
    hf_warmup_seconds: float = 300.0  # how long the start-up ping waits for a scaled-to-zero endpoint
    # HF_MAX_TOKENS: output cap for a DESIGN.md from the fine-tuned model. Training targets run to ~2.5k
    # tokens; runs capped at 3000 cut 13% of replies off, so the cap sits well above (the gateway clamps at 8192).
    hf_max_tokens: int = 8192
    # HF_THINKING=1: let Qwen think before answering. Off by default, as in training and its eval: each
    # request asks for chat_template_kwargs {"enable_thinking": false}.
    hf_thinking: bool = False
    # HF_REPETITION_PENALTY: sent with DESIGN.md requests (vLLM's `repetition_penalty`; 1 = off). Greedy
    # decoding of the v3 model looped on a third of the test rows until the token cap; 1.05 left 13.5% cut
    # off, 1.10 2.7% (its indentation slips are fixed by design.repair). training/out/eval, PROGRESS Phase 15.
    hf_repetition_penalty: float = 1.10
    # HF_TASKS: which tasks go to the HF model when LLM_PROVIDER=hf. The fine-tuned model was trained
    # on "design" only (screenshot → DESIGN.md); "naming" and "spec" reach it zero-shot.
    hf_tasks: tuple[str, ...] = ("naming", "spec", "design")
    # Job queue (worker/queue.py).
    job_store: str = "supabase"  # JOB_STORE: "supabase" (the web app's jobs table) or "sqlite" (local file)
    job_db_path: str = str(Path.home() / "JustCreate" / "jobs.db")
    queue_max_pending: int = 200  # backpressure: past this many waiting jobs, only user-clicked ones are taken
    worker_concurrency: int = 2  # jobs run at once
    # provider → most calls in flight at once; from <PROVIDER>_CONCURRENCY, else LLM_CONCURRENCY. 0 = no limit.
    llm_concurrency: dict[str, int] = field(default_factory=dict)
    # Response cache (worker/cache.py). None (the default here, so tests run uncached) = off.
    llm_cache_path: str | None = None
    llm_cache_ttl_days: float = 30.0  # 0 = off
    # Local storage + sync service (worker/store.py, worker/sync.py), for the desktop app.
    local_home: str = str(Path.home() / "JustCreate")  # JUSTCREATE_HOME: justcreate.db + library/
    local_store: bool = False  # LOCAL_STORE=1: `serve` takes captures on POST /sync and streams GET /events
    sync_max_image_bytes: int = 50_000_000  # SYNC_MAX_IMAGE_MB
    # Measure tools (worker/measure.py). MEASURE_FONTS=0: images with no DOM data skip OCR (seconds per image).
    measure_fonts: bool = True
    # EMBEDDINGS=off: no CLIP image/caption embeddings (clustering then compares tags and captions only).
    # "auto" (default): CLIP when open_clip + torch are installed; the desktop installer leaves them out.
    embeddings: str = "auto"
    # Clustering (worker/cluster.py, COLOR_FONT_TOOLS.md Part 2). CLUSTER_METHOD=legacy: the earlier
    # grouping (HDBSCAN on the distance, min_samples=1). CLUSTER_REFINE=1: an LLM review of the
    # suggestions (off by default: it lowered ARI on the one labelled board, see docs/PROGRESS.md).
    # CLUSTER_LEARN=0: fixed blend weights even when the user's decisions could fit them.
    # CLUSTER_STYLE_PASS=0: no named-style grouping first; similarity groups the whole board.
    cluster_method: str = "umap"
    cluster_selection: str = "eom"  # CLUSTER_SELECTION=leaf: finer families (split real ones on synthetic boards)
    cluster_refine: bool = False
    cluster_learn: bool = True
    cluster_style_pass: bool = True
    # STRUCTURE_MODEL: a DINOv2 model from timm (e.g. vit_small_patch14_dinov2.lvd142m) for a layout /
    # composition embedding blended into clustering. Off when empty (the default).
    structure_model: str | None = None
    # AUTO_DESIGN=1: every analysed image also gets its own DESIGN.md (worker/design.py) without a click.
    auto_design: bool = False
    # Observability (worker/logs.py, worker/crash.py).
    log_format: str = "text"  # LOG_FORMAT=json: JSON lines on the console too (the desktop app's file is always JSON)
    crash_reports: bool = False  # the user opted in (settings screen / CRASH_REPORTS=1)
    crash_report_url: str | None = None  # CRASH_REPORT_URL: where opted-in reports go (https)

    @property
    def hf_ready(self) -> bool:
        """All three HF values set, and the endpoint reached over HTTPS (the key goes with every call)."""
        return bool(self.hf_base_url and self.hf_api_key and self.hf_model and secure_url(self.hf_base_url))

    @property
    def provider(self) -> str | None:
        """The provider for per-image analysis, and the fallback for the others: LLM_PROVIDER if its
        key is set, else Claude, Groq, Gemini in that order, else None (metadata/colour fallback).
        Never "hf": see provider_for."""
        keys = {"anthropic": self.anthropic_api_key, "groq": self.groq_api_key, "gemini": self.gemini_api_key}
        if self.llm_provider in keys and keys[self.llm_provider]:
            return self.llm_provider
        return next((name for name, key in keys.items() if key), None)

    def provider_for(self, task: str) -> str | None:
        """"analysis" → provider. "naming" / "spec" → "hf" when LLM_PROVIDER=hf and the endpoint is
        fully configured (else the same fallback as analysis)."""
        if task != "analysis" and task in self.hf_tasks and self.llm_provider == "hf" and self.hf_ready:
            return "hf"
        return self.provider

    @property
    def analysis_model_name(self) -> str:
        return {"anthropic": self.analysis_model, "gemini": self.gemini_model, "groq": self.groq_vision_model}.get(
            self.provider or "", "heuristic-v1"
        )


def load_settings(require_supabase: bool = True, desktop: bool = False, *, home: Path | None = None) -> Settings:
    """require_supabase=False: the desktop app, which keeps everything local and never calls Supabase.
    desktop=True: also settings.json and the keychain (see the module docstring)."""
    from .logs import add_secret

    env = _env(desktop=True, home=home) if desktop else _env()
    add_secret(*(env.get(k) for k in ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                                      "HF_API_KEY", "SUPABASE_SECRET_KEY")))
    url = env.get("SUPABASE_URL") or env.get("NEXT_PUBLIC_SUPABASE_URL") or ""
    key = env.get("SUPABASE_SECRET_KEY") or ""
    if require_supabase and (not url or not key):
        raise SystemExit("Missing SUPABASE_URL / SUPABASE_SECRET_KEY (see apps/worker/.env.example)")
    return Settings(
        supabase_url=url.rstrip("/"),
        supabase_secret_key=key,
        anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
        gemini_api_key=env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY") or None,
        groq_api_key=env.get("GROQ_API_KEY") or None,
        llm_provider=(env.get("LLM_PROVIDER") or "").strip().lower() or None,
        groq_vision_model=env.get("GROQ_VISION_MODEL", "qwen/qwen3.8-27b"),
        groq_text_model=env.get("GROQ_TEXT_MODEL", "openai/gpt-oss-120b"),
        analysis_model=env.get("ANALYSIS_MODEL", "claude-haiku-5-5"),
        naming_model=env.get("NAMING_MODEL", "claude-sonnet-5-5"),
        gemini_model=env.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        gemini_naming_model=env.get("GEMINI_NAMING_MODEL", "gemini-3.5-flash"),
        clip_model=env.get("CLIP_MODEL", "ViT-B-32"),
        clip_pretrained=env.get("CLIP_PRETRAINED", "laion2b_s34b_b79k"),
        poll_seconds=float(env.get("POLL_SECONDS", "5")),
        max_attempts=int(env.get("MAX_ATTEMPTS", "5")),
        hf_base_url=(env.get("HF_BASE_URL") or "").rstrip("/") or None,
        hf_api_key=env.get("HF_API_KEY") or None,
        hf_model=env.get("HF_MODEL") or None,
        hf_images=env.get("HF_IMAGES", "").strip().lower() in ("1", "true", "yes"),
        llm_max_retries=int(env.get("LLM_MAX_RETRIES", "4")),
        llm_retry_max_wait=float(env.get("LLM_RETRY_MAX_WAIT", "60")),
        llm_connect_timeout=float(env.get("LLM_CONNECT_TIMEOUT", "10")),
        llm_read_timeout=float(env.get("LLM_READ_TIMEOUT", "180")),
        breaker_failures=int(env.get("BREAKER_FAILURES", "3")),
        breaker_cooldown=float(env.get("BREAKER_COOLDOWN", "60")),
        rate_limits={p: (int(env.get(f"{p.upper()}_RPM", "0")), int(env.get(f"{p.upper()}_TPM", "0")))
                     for p in PROVIDERS if env.get(f"{p.upper()}_RPM") or env.get(f"{p.upper()}_TPM")},
        hf_warmup_seconds=float(env.get("HF_WARMUP_SECONDS", "300")),
        hf_max_tokens=max(256, int(env.get("HF_MAX_TOKENS", "8192"))),
        hf_thinking=env.get("HF_THINKING", "").strip().lower() in ("1", "true", "yes"),
        hf_repetition_penalty=max(1.0, float(env.get("HF_REPETITION_PENALTY") or "1.10")),
        hf_tasks=tuple(t for t in (x.strip().lower() for x in env.get("HF_TASKS", "naming,spec,design").split(","))
                       if t in ("naming", "spec", "design")),
        job_store=(env.get("JOB_STORE") or "supabase").strip().lower(),
        job_db_path=env.get("JOB_DB_PATH") or str(Path.home() / "JustCreate" / "jobs.db"),
        queue_max_pending=int(env.get("QUEUE_MAX_PENDING", "200")),
        worker_concurrency=max(1, int(env.get("WORKER_CONCURRENCY", "2"))),
        llm_cache_path=env.get("LLM_CACHE_PATH") or str(Path.home() / "JustCreate" / "llm_cache.db"),
        llm_cache_ttl_days=float(env.get("LLM_CACHE_TTL_DAYS", "30")),
        local_home=str(home if home is not None else home_dir(env)),
        local_store=env.get("LOCAL_STORE", "").strip().lower() in ("1", "true", "yes"),
        sync_max_image_bytes=int(float(env.get("SYNC_MAX_IMAGE_MB", "50")) * 1_000_000),
        measure_fonts=env.get("MEASURE_FONTS", "1").strip().lower() not in ("0", "false", "no"),
        cluster_method="legacy" if env.get("CLUSTER_METHOD", "").strip().lower() == "legacy" else "umap",
        cluster_selection="leaf" if env.get("CLUSTER_SELECTION", "").strip().lower() == "leaf" else "eom",
        cluster_refine=env.get("CLUSTER_REFINE", "").strip().lower() in ("1", "true", "yes", "on"),
        cluster_style_pass=env.get("CLUSTER_STYLE_PASS", "1").strip().lower() not in ("0", "false", "no", "off"),
        cluster_learn=env.get("CLUSTER_LEARN", "1").strip().lower() not in ("0", "false", "no", "off"),
        structure_model=(env.get("STRUCTURE_MODEL") or "").strip() or None,
        auto_design=env.get("AUTO_DESIGN", "").strip().lower() in ("1", "true", "yes"),
        embeddings="off" if env.get("EMBEDDINGS", "").strip().lower() in ("0", "off", "false", "no") else "auto",
        llm_concurrency={p: int(env.get(f"{p.upper()}_CONCURRENCY") or env.get("LLM_CONCURRENCY") or "2") for p in PROVIDERS},
        log_format=(env.get("LOG_FORMAT") or "text").strip().lower(),
        crash_reports=env.get("CRASH_REPORTS", "").strip().lower() in ("1", "true", "yes"),
        crash_report_url=env.get("CRASH_REPORT_URL") or None,
    )
