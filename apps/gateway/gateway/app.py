"""The gateway's HTTP API.

    POST /v1/auth/signup   {email, password, invite?, device?} → {token, ...}   (GATEWAY_SIGNUP)
    POST /v1/auth/login    {email, password, device?}          → {token, ...}   a new token per device
    POST /v1/auth/logout   (Bearer)                            → revokes that token
    GET  /v1/me            (Bearer)                            → today's usage and budget
    GET  /v1/models        (Bearer)                            → the one model served
    POST /v1/chat/completions (Bearer)                         → forwarded to the HF endpoint
    GET  /health

/v1/chat/completions is OpenAI-compatible, so the desktop app's worker talks to it exactly as it
talks to an HF endpoint: HF_BASE_URL=<gateway>/v1, HF_API_KEY=<the user's gateway token>.

Before a request is forwarded: token → user (401 / 403 disabled), at most GATEWAY_USER_CONCURRENCY
in flight and GATEWAY_USER_RPM per minute (429 + Retry-After), the user's and the global daily
token budgets (429 `daily_budget_exceeded`, Retry-After = seconds to UTC midnight, which is longer
than the worker will wait, so it falls back to its other providers at once). The model is always
HF_MODEL and max_tokens is clamped. Usage comes from the endpoint's `usage` (streams ask for it
with stream_options.include_usage), or is estimated from the text when it doesn't send one.

Errors use the OpenAI shape {"error": {"message", "type", "code"}}. 400/413/422 from the endpoint
pass through with their body (the worker reads them to learn the endpoint refuses JSON-schema
mode); 429/503 pass through with Retry-After; an endpoint that refuses our key answers 502 without
details. Logs carry ids, counts, statuses and timings, never prompts, images, replies or keys.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from . import __version__, auth
from .config import Settings
from .limits import InFlight, RateLimiter, next_utc_midnight, seconds_to_reset, utc_day
from .store import Conflict, Store, User

log = logging.getLogger("gateway")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_PASS_THROUGH = {400, 413, 422}
MAX_MESSAGES = 200


class Credentials(BaseModel):
    email: str = ""
    password: str = ""
    invite: str | None = None
    device: str | None = None


def error(status: int, message: str, code: str, kind: str = "invalid_request_error", headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status_code=status, headers=headers)


def create_app(settings: Settings, store: Store | None = None, transport: httpx.AsyncBaseTransport | None = None,
               clock=time.time, monotonic=time.monotonic) -> FastAPI:
    store = store or Store(settings.db_path, clock=clock)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await upstream.aclose()

    app = FastAPI(title="JustCreate gateway", version=__version__, docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.store = store
    rpm = RateLimiter(settings.user_rpm, clock=monotonic)
    auth_ip = RateLimiter(settings.auth_per_minute, clock=monotonic)
    auth_email = RateLimiter(settings.auth_per_minute, clock=monotonic)
    in_flight = InFlight(settings.user_concurrency)
    upstream = httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(settings.read_timeout, connect=settings.connect_timeout),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        given = request.headers.get("x-request-id", "")
        rid = given if _REQUEST_ID.match(given) else uuid.uuid4().hex
        request.state.rid = rid
        started = monotonic()
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        if request.url.path != "/health":
            log.info("http", extra={"fields": {"request_id": rid, "method": request.method, "path": request.url.path,
                                               "status": response.status_code, "ms": round((monotonic() - started) * 1000)}})
        return response

    # ---------- auth ----------

    def client_ip(request: Request) -> str:
        if settings.trust_proxy and request.headers.get("x-forwarded-for"):
            return request.headers["x-forwarded-for"].split(",")[0].strip()
        return request.client.host if request.client else "?"

    def throttle_auth(request: Request, email: str) -> JSONResponse | None:
        wait = max(auth_ip.hit("ip:" + client_ip(request)), auth_email.hit("email:" + email) if email else 0)
        if wait:
            return error(429, "Too many attempts. Try again in a minute.", "rate_limited", "rate_limit_error",
                         {"Retry-After": str(int(wait) + 1)})
        return None

    def issued(user: User, token: str) -> dict:
        return {"token": token, "token_type": "bearer", "user": {"id": user.id, "email": user.email}}

    @app.post("/v1/auth/signup")
    def signup(body: Credentials, request: Request):
        email = auth.normalise_email(body.email)
        if limited := throttle_auth(request, email or ""):
            return limited
        if settings.signup == "closed":
            return error(403, "Sign-up is closed.", "signup_closed", "permission_error")
        if not email:
            return error(400, "Enter a valid email address.", "invalid_email")
        if problem := auth.password_problem(body.password):
            return error(400, problem, "weak_password")
        invite = (body.invite or "").strip().lower() if settings.signup == "invite" else None
        if settings.signup == "invite" and not invite:
            return error(403, "Sign-up needs an invite code.", "invite_required", "permission_error")
        try:
            user = store.create_user(email, auth.hash_password(body.password), invite=invite)
        except Conflict as err:
            if str(err) == "invite":
                return error(403, "That invite code is not valid or was already used.", "invalid_invite", "permission_error")
            return error(409, "An account with this email already exists. Log in instead.", "email_taken")
        log.info("signup", extra={"fields": {"request_id": request.state.rid, "user_id": user.id}})
        return JSONResponse(issued(user, store.issue_token(user.id, body.device)), status_code=201)

    @app.post("/v1/auth/login")
    def login(body: Credentials, request: Request):
        email = auth.normalise_email(body.email) or ""
        if limited := throttle_auth(request, email):
            return limited
        found = store.user_by_email(email) if email else None
        user, stored = found if found else (None, None)
        ok = auth.verify_password(body.password or "", stored)  # runs scrypt even for unknown emails
        if not ok or user is None:
            return error(401, "Wrong email or password.", "invalid_credentials", "authentication_error")
        if user.disabled:
            return error(403, "This account is disabled.", "account_disabled", "permission_error")
        log.info("login", extra={"fields": {"request_id": request.state.rid, "user_id": user.id}})
        return issued(user, store.issue_token(user.id, body.device))

    def bearer(request: Request) -> str:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    def authenticate(request: Request) -> User | JSONResponse:
        token = bearer(request)
        user = store.user_for_token(token) if token else None
        if user is None:
            return error(401, "Missing or invalid API token. Log in to JustCreate again.", "invalid_token",
                         "authentication_error", {"WWW-Authenticate": "Bearer"})
        if user.disabled:
            return error(403, "This account is disabled.", "account_disabled", "permission_error")
        return user

    @app.post("/v1/auth/logout")
    def logout(request: Request):
        user = authenticate(request)
        if isinstance(user, JSONResponse):
            return user
        store.revoke_token(bearer(request))
        return {"ok": True}

    def budget_of(user: User) -> int:
        return settings.daily_tokens if user.daily_tokens is None else user.daily_tokens

    @app.get("/v1/me")
    def me(request: Request):
        user = authenticate(request)
        if isinstance(user, JSONResponse):
            return user
        now = clock()
        used = store.usage(user.id, utc_day(now))
        budget = budget_of(user)
        return {"user": {"id": user.id, "email": user.email},
                "today": {"requests": used.requests, "errors": used.errors, "prompt_tokens": used.prompt_tokens,
                          "completion_tokens": used.completion_tokens, "tokens": used.tokens},
                "daily_tokens": budget, "remaining_tokens": max(0, budget - used.tokens),
                "resets_at": next_utc_midnight(now).isoformat()}

    @app.get("/v1/models")
    def models(request: Request):
        user = authenticate(request)
        if isinstance(user, JSONResponse):
            return user
        return {"object": "list", "data": [{"id": settings.hf_model, "object": "model", "owned_by": "justcreate"}]}

    @app.get("/health")
    def health():
        return {"ok": True, "version": __version__, "upstream_configured": settings.upstream_ready}

    # ---------- chat completions ----------

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        rid = request.state.rid
        user = authenticate(request)
        if isinstance(user, JSONResponse):
            return user
        raw = await read_body(request, settings.max_body_bytes)
        if raw is None:
            return error(413, f"Request is larger than {settings.max_body_bytes // (1024 * 1024)} MB.", "request_too_large")
        body, problem = parse_chat(raw)
        if problem:
            return error(400, problem, "invalid_request")

        if not in_flight.acquire(user.id):
            return error(429, "Too many requests at once from this account.", "too_many_concurrent", "rate_limit_error",
                         {"Retry-After": "2"})
        release = True
        try:
            if wait := rpm.hit(f"user:{user.id}"):
                return error(429, "Rate limit reached: slow down.", "rate_limited", "rate_limit_error",
                             {"Retry-After": str(int(wait) + 1)})
            now = clock()
            day = utc_day(now)
            prompt_estimate = estimate_prompt(body["messages"])
            budget = budget_of(user)
            if store.usage(user.id, day).tokens + prompt_estimate > budget:
                return error(429, f"Daily budget of {budget} tokens used up; it resets at 00:00 UTC.", "daily_budget_exceeded",
                             "rate_limit_error", {"Retry-After": str(seconds_to_reset(now))})
            if settings.global_daily_tokens and store.total_tokens(day) + prompt_estimate > settings.global_daily_tokens:
                log.warning("global budget reached", extra={"fields": {"request_id": rid, "day": day}})
                return error(429, "The service's daily capacity is used up; it resets at 00:00 UTC.", "service_budget_exceeded",
                             "rate_limit_error", {"Retry-After": str(seconds_to_reset(now))})

            stream = body.get("stream") is True
            forward = prepare(body, settings, stream)
            headers = {"Authorization": f"Bearer {settings.hf_api_key}", "Content-Type": "application/json", "X-Request-ID": rid}
            if (key := request.headers.get("idempotency-key")) and len(key) <= 200:
                headers["Idempotency-Key"] = key
            if stream:
                headers["Accept"] = "text/event-stream"
            meta = {"request_id": rid, "user_id": user.id, "model": settings.hf_model, "stream": stream,
                    "max_tokens": forward["max_tokens"]}
            started = monotonic()
            upstream_request = upstream.build_request("POST", f"{settings.hf_base_url}/chat/completions",
                                                      content=json.dumps(forward).encode(), headers=headers)
            try:
                response = await upstream.send(upstream_request, stream=stream)
            except httpx.TimeoutException:
                return finish_error(user, day, meta, started, 504, "The model endpoint timed out.", "upstream_timeout")
            except httpx.HTTPError as err:
                meta["detail"] = type(err).__name__
                return finish_error(user, day, meta, started, 502, "The model endpoint could not be reached.", "upstream_unreachable")

            if response.status_code >= 400:
                text = (await response.aread()).decode("utf-8", "replace") if stream else response.text
                await response.aclose()
                return upstream_error(user, day, meta, started, response.status_code, text, response.headers.get("retry-after"))

            if not stream:
                try:
                    data = response.json()
                except ValueError:
                    return finish_error(user, day, meta, started, 502, "The model endpoint sent a reply that isn't JSON.", "upstream_bad_reply")
                usage = data.get("usage") or {}
                completion = "".join(((c.get("message") or {}).get("content") or "") for c in data.get("choices") or [])
                record(user, day, meta, started, 200, usage, prompt_estimate, completion)
                return Response(response.content, status_code=200, media_type="application/json")

            release = False  # the stream's own finally releases it
            return StreamingResponse(relay(response, user, day, meta, started, prompt_estimate),
                                     media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        finally:
            if release:
                in_flight.release(user.id)

    async def relay(response: httpx.Response, user: User, day: str, meta: dict, started: float, prompt_estimate: int):
        """Passes the endpoint's SSE lines through as they come and counts the tokens on the way."""
        usage: dict = {}
        text: list[str] = []
        first: float | None = None
        status = 200
        try:
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data and data != "[DONE]":
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            chunk = {}
                        if isinstance(chunk, dict):
                            usage = chunk.get("usage") or usage
                            for choice in chunk.get("choices") or []:
                                text.append(((choice or {}).get("delta") or {}).get("content") or "")
                    if first is None:
                        first = monotonic()
                yield line + "\n"
        except httpx.HTTPError as err:
            # The endpoint dropped the stream. An error event makes the worker retry the call.
            status = 502
            meta["detail"] = type(err).__name__
            yield 'data: {"error": {"message": "The model endpoint stopped mid-reply.", "code": "upstream_stream_cut"}}\n\n'
        finally:
            await response.aclose()
            in_flight.release(user.id)
            if first is not None:
                meta["ttft_ms"] = round((first - started) * 1000)
            record(user, day, meta, started, status, usage, prompt_estimate, "".join(text))

    def record(user: User, day: str, meta: dict, started: float, status: int, usage: dict, prompt_estimate: int, completion: str) -> None:
        prompt = _int(usage.get("prompt_tokens"))
        out = _int(usage.get("completion_tokens"))
        estimated = prompt is None or out is None
        prompt = prompt_estimate if prompt is None else prompt
        out = len(completion) // 4 if out is None else out
        store.record(user.id, day, prompt, out, error=status >= 400)
        log.info("chat", extra={"fields": {**meta, "status": status, "ms": round((monotonic() - started) * 1000),
                                           "prompt_tokens": prompt, "completion_tokens": out, "estimated": estimated}})

    def finish_error(user: User, day: str, meta: dict, started: float, status: int, message: str, code: str,
                     headers: dict | None = None, kind: str = "api_error") -> JSONResponse:
        store.record(user.id, day, error=True)
        log.warning("chat", extra={"fields": {**meta, "status": status, "code": code, "ms": round((monotonic() - started) * 1000)}})
        return error(status, message, code, kind, headers)

    def upstream_error(user: User, day: str, meta: dict, started: float, status: int, text: str, retry_after: str | None) -> Response:
        meta = {**meta, "upstream_status": status}
        headers = {"Retry-After": retry_after} if retry_after else None
        if status in _PASS_THROUGH:
            store.record(user.id, day, error=True)
            log.warning("chat", extra={"fields": {**meta, "status": status, "ms": round((monotonic() - started) * 1000)}})
            return Response(text.encode(), status_code=status, media_type="application/json")
        if status in (401, 403, 404):
            log.error("the HF endpoint refused the gateway's key or model; check HF_API_KEY / HF_BASE_URL / HF_MODEL",
                      extra={"fields": {"request_id": meta["request_id"], "upstream_status": status}})
            return finish_error(user, day, meta, started, 502, "The model service is misconfigured. Try again later.", "upstream_config")
        if status == 429 or status == 503:
            return finish_error(user, day, meta, started, status, f"The model endpoint is busy: {text[:200]}", "upstream_busy", headers)
        return finish_error(user, day, meta, started, 502, f"The model endpoint failed ({status}).", "upstream_error", headers)

    return app


async def read_body(request: Request, limit: int) -> bytes | None:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    buf = bytearray()
    async for part in request.stream():
        buf += part
        if len(buf) > limit:
            return None
    return bytes(buf)


def parse_chat(raw: bytes) -> tuple[dict, str | None]:
    try:
        body = json.loads(raw)
    except ValueError:
        return {}, "The request body must be JSON."
    if not isinstance(body, dict):
        return {}, "The request body must be a JSON object."
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or len(messages) > MAX_MESSAGES:
        return body, f"`messages` must be a list of 1 to {MAX_MESSAGES} messages."
    if not all(isinstance(m, dict) and isinstance(m.get("role"), str) for m in messages):
        return body, "Each message needs a `role`."
    for name in ("max_tokens", "max_completion_tokens"):
        value = body.get(name)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
            return body, f"`{name}` must be a positive whole number."
    return body, None


def prepare(body: dict, settings: Settings, stream: bool) -> dict:
    """The request as sent on: our model, one choice, max_tokens within the cap, usage in streams."""
    forward = {k: v for k, v in body.items() if k not in ("model", "max_completion_tokens", "n", "stream_options", "user")}
    asked = body.get("max_completion_tokens") or body.get("max_tokens") or settings.max_output_tokens
    forward["model"] = settings.hf_model
    forward["max_tokens"] = min(asked, settings.max_output_tokens)
    if stream:
        forward["stream_options"] = {"include_usage": True}
    return forward


def estimate_prompt(messages: list[dict]) -> int:
    """Rough tokens in the prompt (4 characters a token, 1000 an image), as the worker estimates."""
    chars = images = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    chars += len(part.get("text") or "")
                elif isinstance(part, dict):
                    images += 1
    return chars // 4 + 1000 * images


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class JsonFormatter(logging.Formatter):
    """One JSON object per line: time, level, message and the record's `fields`."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
               "level": record.levelname.lower(), "msg": record.getMessage(), **getattr(record, "fields", {})}
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)
