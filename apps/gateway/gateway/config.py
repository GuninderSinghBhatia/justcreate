"""Gateway settings, read from the environment, then apps/gateway/.env.

The gateway holds the Hugging Face key (HF_BASE_URL / HF_API_KEY / HF_MODEL, the same names the
worker uses when it talks to the endpoint directly); desktop apps only ever see their own
gateway token.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

SIGNUP_MODES = ("open", "invite", "closed")
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.split(" #")[0].strip().strip('"').strip("'")
    return values


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    # The HF Inference Endpoint (OpenAI-compatible): its .../v1 URL, key and the model it serves.
    hf_base_url: str = ""
    hf_api_key: str = ""
    hf_model: str = ""
    db_path: str = "gateway.db"
    signup: str = "invite"  # open | invite (one-use codes from `python -m gateway invite`) | closed
    daily_tokens: int = 200_000  # per user per UTC day (prompt + completion); a user's own value wins
    global_daily_tokens: int = 0  # all users together per UTC day, caps the HF bill; 0 = no cap
    user_rpm: int = 30  # chat requests per user per minute
    user_concurrency: int = 4  # chat requests per user in flight at once
    auth_per_minute: int = 10  # sign-up / login attempts per client IP and per email, per minute
    max_body_bytes: int = 16 * 1024 * 1024
    max_output_tokens: int = 8192  # max_tokens is clamped to this
    connect_timeout: float = 10.0
    read_timeout: float = 180.0
    trust_proxy: bool = False  # take the client IP from X-Forwarded-For (only behind your own proxy)

    @property
    def upstream_ready(self) -> bool:
        return bool(self.hf_base_url and self.hf_api_key and self.hf_model)


def load_settings(require_upstream: bool = True, env: dict[str, str] | None = None) -> Settings:
    if env is None:
        env = _read_env_file(_ENV_FILE)
        env.update({k: v for k, v in os.environ.items() if v})

    def num(name: str, default: float, cast=int):
        raw = env.get(name)
        if raw in (None, ""):
            return default
        try:
            value = cast(raw)
        except ValueError as err:
            raise ConfigError(f"{name} must be a number, got {raw!r}") from err
        if value < 0:
            raise ConfigError(f"{name} must not be negative")
        return value

    signup = env.get("GATEWAY_SIGNUP", "invite").lower()
    if signup not in SIGNUP_MODES:
        raise ConfigError(f"GATEWAY_SIGNUP must be one of {', '.join(SIGNUP_MODES)}")
    settings = Settings(
        hf_base_url=env.get("HF_BASE_URL", "").rstrip("/"),
        hf_api_key=env.get("HF_API_KEY", ""),
        hf_model=env.get("HF_MODEL", ""),
        db_path=env.get("GATEWAY_DB_PATH", "gateway.db"),
        signup=signup,
        daily_tokens=num("GATEWAY_DAILY_TOKENS", 200_000),
        global_daily_tokens=num("GATEWAY_GLOBAL_DAILY_TOKENS", 0),
        user_rpm=num("GATEWAY_USER_RPM", 30),
        user_concurrency=num("GATEWAY_USER_CONCURRENCY", 4),
        auth_per_minute=num("GATEWAY_AUTH_PER_MINUTE", 10),
        max_body_bytes=int(num("GATEWAY_MAX_BODY_MB", 16, float) * 1024 * 1024),
        max_output_tokens=num("GATEWAY_MAX_OUTPUT_TOKENS", 8192),
        connect_timeout=num("GATEWAY_CONNECT_TIMEOUT", 10.0, float),
        read_timeout=num("GATEWAY_READ_TIMEOUT", 180.0, float),
        trust_proxy=env.get("GATEWAY_TRUST_PROXY", "") in ("1", "true", "yes"),
    )
    if require_upstream and not settings.upstream_ready:
        raise ConfigError("Set HF_BASE_URL, HF_API_KEY and HF_MODEL (the Hugging Face endpoint the gateway forwards to)")
    if require_upstream and not settings.hf_base_url.startswith("https://") and not _local(settings.hf_base_url):
        raise ConfigError("HF_BASE_URL must be https:// (the key travels with every request)")
    return settings


def _local(url: str) -> bool:
    return url.startswith(("http://127.0.0.1", "http://localhost"))
