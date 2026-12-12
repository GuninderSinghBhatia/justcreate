"""End-to-end fixtures: real processes wherever the product has a process boundary.

    mock HF endpoint (mock_hf.py, in this process)
        ↑ HTTP
    gateway (apps/gateway, its own process and venv)
        ↑ HTTP
    worker LLM client (worker/llm.py, in this process: structured(), reliability, metrics)

    native host (python -m worker.native_host, a process per browser connection, like Chrome starts it)
        ↓ HTTP
    desktop app (python -m worker app, its own process)

Run from apps/worker so the worker's venv is used:  uv run --group dev pytest ../../e2e
The gateway's venv must exist:                      cd apps/gateway && uv sync
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

E2E_DIR = Path(__file__).resolve().parent
REPO = E2E_DIR.parent
WORKER_DIR = REPO / "apps" / "worker"
GATEWAY_DIR = REPO / "apps" / "gateway"
sys.path.insert(0, str(WORKER_DIR))
sys.path.insert(0, str(E2E_DIR))

from mock_hf import MockServer  # noqa: E402

UPSTREAM_KEY = "hf_e2e_upstream_key_not_real"
UPSTREAM_MODEL = "justcreate/e2e-pinned-model"
PASSWORD = "correct horse battery staple"
EXT_ID = "abcdefghijklmnopabcdefghijklmnop"
ORIGIN = f"chrome-extension://{EXT_ID}/"


def venv_python(project: Path) -> Path:
    exe = project / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return exe


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url: str, proc: subprocess.Popen | None = None, seconds: float = 30) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"process exited with {proc.returncode} before {url} answered")
        try:
            if httpx.get(url, timeout=1, trust_env=False).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{url} did not answer within {seconds:.0f}s")


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)


# ---------- mock endpoint ----------

@pytest.fixture(scope="session")
def mock():
    with MockServer() as server:
        yield server


@pytest.fixture(autouse=True)
def _fresh_mock(request):
    if "mock" in request.fixturenames:
        request.getfixturevalue("mock").reset()
    yield


# ---------- gateway ----------

class Gateway:
    def __init__(self, url: str, proc: subprocess.Popen, db: Path, log: Path):
        self.url, self.proc, self.db, self.log = url, proc, db, log

    def signup(self, email: str | None = None) -> str:
        email = email or f"user-{time.monotonic_ns()}@example.com"
        r = httpx.post(f"{self.url}/v1/auth/signup", json={"email": email, "password": PASSWORD}, trust_env=False)
        assert r.status_code == 201, r.text
        return r.json()["token"]

    def cli(self, *args: str) -> str:
        """python -m gateway <args> against this gateway's database (the admin CLI)."""
        out = subprocess.run([str(venv_python(GATEWAY_DIR)), "-m", "gateway", *args], cwd=GATEWAY_DIR,
                             env={**os.environ, "GATEWAY_DB_PATH": str(self.db)}, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        return out.stdout

    def log_lines(self) -> list[dict]:
        lines = []
        for raw in self.log.read_text(encoding="utf-8", errors="replace").splitlines():
            with contextlib.suppress(ValueError):
                lines.append(json.loads(raw))
        return lines


@contextlib.contextmanager
def run_gateway(upstream_url: str, tmp: Path, **overrides: str):
    python = venv_python(GATEWAY_DIR)
    if not python.exists():
        pytest.skip(f"no gateway venv at {python}: run `uv sync` in apps/gateway")
    tmp.mkdir(parents=True, exist_ok=True)
    port = free_port()
    db = tmp / "gateway.db"
    env = {
        **os.environ,
        "HF_BASE_URL": f"{upstream_url}/v1", "HF_API_KEY": UPSTREAM_KEY, "HF_MODEL": UPSTREAM_MODEL,
        "GATEWAY_DB_PATH": str(db), "GATEWAY_SIGNUP": "open", "GATEWAY_AUTH_PER_MINUTE": "10000",
        "GATEWAY_USER_RPM": "100000", "GATEWAY_USER_CONCURRENCY": "64", "GATEWAY_DAILY_TOKENS": "100000000",
        "GATEWAY_GLOBAL_DAILY_TOKENS": "0", "GATEWAY_CONNECT_TIMEOUT": "2", "GATEWAY_READ_TIMEOUT": "3",
        "HOST": "127.0.0.1", "PORT": str(port), "PYTHONUNBUFFERED": "1",
        **overrides,
    }
    log = tmp / "gateway.log"
    with open(log, "wb") as out:
        proc = subprocess.Popen([str(python), "-m", "gateway", "serve"], cwd=GATEWAY_DIR, env=env,
                                stdout=out, stderr=subprocess.STDOUT)
    gateway = Gateway(f"http://127.0.0.1:{port}", proc, db, log)
    try:
        wait_http(f"{gateway.url}/health", proc)
        yield gateway
    finally:
        stop(proc)


@pytest.fixture(scope="session")
def gateway(mock, tmp_path_factory):
    with run_gateway(mock.url, tmp_path_factory.mktemp("gateway")) as gw:
        yield gw


# ---------- the worker's LLM client ----------

def worker_settings(base_url: str, token: str, **overrides):
    """Settings for llm.structured(): naming/spec go to `base_url` (the gateway) with LLM_PROVIDER=hf,
    and Claude (pointed at the mock with ANTHROPIC_BASE_URL) is the fallback. No real keys."""
    from worker.config import Settings

    base = Settings(
        supabase_url="https://example.supabase.co", supabase_secret_key="x",
        anthropic_api_key="sk-ant-e2e-not-real", gemini_api_key=None, groq_api_key=None, llm_provider="hf",
        analysis_model="claude-haiku-5-5", naming_model="claude-sonnet-5-5", gemini_model="g", gemini_naming_model="g",
        groq_vision_model="gv", groq_text_model="gt", clip_model="ViT-B-32", clip_pretrained="openai",
        poll_seconds=1.0, max_attempts=3,
        hf_base_url=f"{base_url}/v1", hf_api_key=token, hf_model="whatever-the-client-asks",
        llm_max_retries=3, llm_retry_max_wait=10.0, llm_connect_timeout=2.0, llm_read_timeout=10.0,
        breaker_failures=50, breaker_cooldown=60.0,
    )
    return dataclasses.replace(base, **overrides)


class Sleeps(list):
    """The waits reliability asked for (Retry-After, backoff); each really sleeps at most 0.2 s."""


@pytest.fixture(autouse=True)
def _fresh_worker(monkeypatch, mock):
    from worker import keychain, llm, metrics, reliability

    reliability.reset()
    metrics.reset()
    sleeps = Sleeps()

    def sleep(seconds):
        sleeps.append(seconds)
        time.sleep(min(seconds, 0.2))

    monkeypatch.setattr(reliability, "_sleep", sleep)
    monkeypatch.setattr(keychain, "_backend", keychain.MemoryKeychain())
    monkeypatch.setattr(llm, "_hf_client", None)
    monkeypatch.setattr(llm, "_hf_schema_mode", None)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock.url)  # the fallback provider, mocked too
    yield sleeps
    if llm._hf_client is not None:
        llm._hf_client.close()
    reliability.reset()
    metrics.reset()


@pytest.fixture
def sleeps(_fresh_worker) -> Sleeps:
    return _fresh_worker


# ---------- desktop app + native host ----------

class DesktopApp:
    """`python -m worker app --background` on a scratch JUSTCREATE_HOME; start() / stop() / restart()."""

    def __init__(self, home: Path):
        self.home = home
        self.proc: subprocess.Popen | None = None
        self.extra_env: dict[str, str] = {}

    @property
    def library(self) -> Path:
        return self.home / "library"

    def env(self) -> dict[str, str]:
        return {**os.environ, "JUSTCREATE_HOME": str(self.home), "JOB_DB_PATH": str(self.home / "jobs.db"),
                "JUSTCREATE_EXTENSION_IDS": EXT_ID, "PYTHONPATH": str(WORKER_DIR), "UPDATE_FEED_URL": "",
                "PYTHONUNBUFFERED": "1", **self.extra_env}

    def _token(self) -> str | None:
        with contextlib.suppress(ValueError, OSError, KeyError, TypeError):
            return json.loads((self.home / "app.json").read_text(encoding="utf-8"))["token"]
        return None

    def start(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        # The token is new every run: a different one means this run wrote app.json (a venv's
        # python.exe on Windows is a launcher, so the pid in the file isn't Popen's pid).
        stale = self._token()
        self.proc = subprocess.Popen([sys.executable, "-m", "worker", "app", "--background"], cwd=WORKER_DIR,
                                     env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + 60
        info = self.home / "app.json"
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"desktop app exited with {self.proc.returncode}; see {self.home / 'logs' / 'app.log'}")
            if info.exists():
                with contextlib.suppress(ValueError, OSError, KeyError):
                    data = json.loads(info.read_text(encoding="utf-8"))
                    if data["token"] != stale:
                        wait_http(f"http://127.0.0.1:{data['port']}/health", self.proc, 30)
                        return
            time.sleep(0.2)
        raise RuntimeError("desktop app did not start")

    def stop(self, keep_app_json: bool = False) -> None:
        """Ends the process. On Windows that's TerminateProcess, so the app can't remove its
        app.json: keep_app_json=True leaves that stale file, like a crash would."""
        port = None
        with contextlib.suppress(ValueError, OSError, KeyError):
            port = json.loads((self.home / "app.json").read_text(encoding="utf-8"))["port"]
        if self.proc:
            stop(self.proc)
            self.proc = None
        if port:  # the real interpreter (a launcher's child) must be gone too
            end = time.monotonic() + 10
            while time.monotonic() < end:
                try:
                    httpx.get(f"http://127.0.0.1:{port}/health", timeout=0.5, trust_env=False)
                except httpx.HTTPError:
                    break
                time.sleep(0.2)
            else:
                raise RuntimeError(f"the desktop app still answers on port {port} after stop")
        if not keep_app_json:
            (self.home / "app.json").unlink(missing_ok=True)

    def restart(self) -> None:
        self.stop()
        self.start()


@pytest.fixture
def desktop(tmp_path):
    app = DesktopApp(tmp_path / "JustCreate")
    yield app
    app.stop()


def host_session(home: Path, messages: list[dict], origin: str = ORIGIN, timeout: float = 120) -> tuple[int, list[dict]]:
    """One browser connection: starts the native host like Chrome does (origin argument, framed
    stdin), sends `messages`, closes stdin, and returns (exit code, every reply)."""
    env = {**os.environ, "JUSTCREATE_HOME": str(home), "JUSTCREATE_EXTENSION_IDS": EXT_ID, "PYTHONPATH": str(WORKER_DIR)}
    data = b"".join(_frame(m) for m in messages)
    proc = subprocess.run([sys.executable, "-m", "worker.native_host", origin, "--parent-window=0"], cwd=WORKER_DIR,
                          input=data, capture_output=True, env=env, timeout=timeout)
    return proc.returncode, _unframe(proc.stdout)


def _frame(message: dict) -> bytes:
    import struct

    body = json.dumps(message).encode()
    return struct.pack("=I", len(body)) + body


def _unframe(data: bytes) -> list[dict]:
    import io

    from worker import native_host as nh

    out, stream = [], io.BytesIO(data)
    while True:
        try:
            out.append(nh.read_message(stream))
        except nh.StreamClosed:
            return out
