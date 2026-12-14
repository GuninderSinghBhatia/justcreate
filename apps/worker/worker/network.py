"""Is the network there for a model call? (Part 4 §25 offline behaviour.)

The desktop app captures, stores, measures and clusters with no network at all. Only the model calls
(cluster names, design.md, one image's DESIGN.md) need it, and when it is gone those jobs should wait
("Waiting for network") and run once it is back, instead of failing or settling for a draft.

`online(settings, task)` opens a TCP connection to the first provider host the task would use (the
HF endpoint / gateway, else Claude, Groq or Gemini), with a short timeout; the answer is kept for
CACHE_SECONDS so a queue full of jobs doesn't probe once per job. With no provider configured there is
nothing to wait for, so it answers True (the jobs write their no-model drafts as before).
"""

from __future__ import annotations

import os
import socket
import threading
import time
from urllib.parse import urlsplit

from .config import Settings

CACHE_SECONDS = 20.0
TIMEOUT = 3.0
WAIT_SECONDS = 60  # a job waiting for the network is tried again this often
WAITING = "Waiting for network"

# The SDKs' default hosts; the *_BASE_URL variables (tests, proxies) win.
HOSTS = {
    "anthropic": ("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
    "groq": ("GROQ_BASE_URL", "https://api.groq.com"),
    "gemini": ("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com"),
}

_lock = threading.Lock()
_cache: dict[tuple[str, int], tuple[float, bool]] = {}


def endpoint(settings: Settings, provider: str) -> tuple[str, int] | None:
    """(host, port) a provider's calls go to, or None when it has no address."""
    if provider == "hf":
        url = settings.hf_base_url
    elif provider in HOSTS:
        var, default = HOSTS[provider]
        url = os.environ.get(var) or default
    else:
        return None
    if not url:
        return None
    parts = urlsplit(url)
    if not parts.hostname:
        return None
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def reachable(host: str, port: int, timeout: float = TIMEOUT, clock=time.monotonic) -> bool:
    key = (host, port)
    now = clock()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    try:
        with socket.create_connection((host, port), timeout=timeout):
            ok = True
    except OSError:  # no DNS, no route, refused, timed out: all "not now"
        ok = False
    with _lock:
        _cache[key] = (clock(), ok)
    return ok


def online(settings: Settings, task: str) -> bool:
    """A model call for `task` can go out: one of its providers' hosts answers (or none is set)."""
    from . import llm

    addresses = [a for r in llm.routes(settings, task) if (a := endpoint(settings, r.provider))]
    if not addresses:
        return True
    return any(reachable(host, port) for host, port in addresses)


def forget() -> None:
    """Drops cached answers (tests; the settings page changed the provider)."""
    with _lock:
        _cache.clear()
