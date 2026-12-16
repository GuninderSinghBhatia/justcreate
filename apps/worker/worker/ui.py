"""The desktop app's own page, at http://127.0.0.1:<port>/ui/: the boards (saved images, clusters,
design.md, each image's DESIGN.md, the job panel: worker/ui_board.py), settings (gateway sign-in, API
keys in the OS keychain, crash reports), metrics and the log viewer.

Who may open it: only something that can read <JUSTCREATE_HOME>/app.json. `JustCreate.exe` (the
Start menu entry) run while the app is running posts the app.json token to POST /ui/session, gets a
one-time code (60 s) and opens /ui/open?code=… in the app window (the browser without one), which sets an HttpOnly,
SameSite=Strict session cookie. Every API call also needs a loopback Host header (DNS rebinding) and
the X-JustCreate-UI header (a cross-site page can't send it without a CORS preflight this app never
answers). Keys are write-only here: the page only ever sees their last 4 characters.
"""

from __future__ import annotations

import hmac
import logging
import platform
import secrets
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

from . import chatgpt_plan, config, crash, keychain, logs, metrics
from .version import APP_NAME, APP_VERSION

log = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("ui_static")
UI_HEADER = "X-JustCreate-UI"
COOKIE = "jc_ui"
CODE_SECONDS = 60
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
PROVIDERS = ("", "hf", "anthropic", "groq", "gemini")
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}


class Sessions:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._codes: dict[str, float] = {}
        self._sessions: set[str] = set()
        self._lock = threading.Lock()

    def code(self) -> str:
        code = secrets.token_urlsafe(24)
        with self._lock:
            now = self.clock()
            self._codes = {c: t for c, t in self._codes.items() if t > now}
            self._codes[code] = now + CODE_SECONDS
        return code

    def redeem(self, code: str) -> str | None:
        with self._lock:
            expires = self._codes.pop(code, None)
            if expires is None or expires < self.clock():
                return None
            session = secrets.token_urlsafe(32)
            self._sessions.add(session)
            return session

    def valid(self, session: str | None) -> bool:
        with self._lock:
            return bool(session) and any(hmac.compare_digest(session, s) for s in self._sessions)


def gateway_login(url: str, email: str, password: str, client: httpx.Client | None = None) -> str:
    """POST <gateway>/v1/auth/login → the token. Raises ValueError with a message for the user."""
    own = client is None
    client = client or httpx.Client(timeout=20.0)
    try:
        response = client.post(f"{url}/v1/auth/login", json={
            "email": email, "password": password, "device": f"{APP_NAME} {APP_VERSION} on {platform.system()}"})
    except httpx.HTTPError as err:
        raise ValueError(f"Couldn't reach the gateway ({type(err).__name__}).") from err
    finally:
        if own:
            client.close()
    if response.status_code != 200:
        try:
            message = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = f"The gateway answered {response.status_code}."
        raise ValueError(message)
    token = (response.json() or {}).get("token")
    if not isinstance(token, str) or not token:
        raise ValueError("The gateway sent no token.")
    return token


def gateway_logout(url: str, token: str, client: httpx.Client | None = None) -> None:
    own = client is None
    client = client or httpx.Client(timeout=10.0)
    try:
        client.post(f"{url}/v1/auth/logout", headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        pass  # signed out here either way; the token stays revocable on the gateway
    finally:
        if own:
            client.close()


def normalise_gateway(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3]
    if not config.secure_url(url):
        raise ValueError("The gateway address must start with https://")
    return url


def mount(app: Any, *, home: Path, token: str, store=None, reload: Callable[[], Any] | None = None,
          sessions: Sessions | None = None, http: httpx.Client | None = None, queue=None,
          wake: Callable[[], None] | None = None, events=None) -> Sessions:
    """Adds /ui/* to the desktop app. `reload` is called after a settings change (re-reads them)."""
    sessions = sessions or Sessions()
    log_file = home / "logs" / "app.log"
    chatgpt = chatgpt_plan.Login(home)

    def local_only(request: Request) -> None:
        host = urlsplit("//" + (request.headers.get("host") or "")).hostname
        if host not in LOOPBACK_HOSTS:
            raise HTTPException(403, "local requests only")

    def signed_in(request: Request) -> None:
        local_only(request)
        if request.headers.get(UI_HEADER) != "1" or not sessions.valid(request.cookies.get(COOKIE)):
            raise HTTPException(401, "open JustCreate from the Start menu (or the app) to use this page")
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).hostname not in LOOPBACK_HOSTS:
            raise HTTPException(403, "cross-site request")

    def changed() -> None:
        if reload:
            reload()

    def cookie_ok(request: Request) -> bool:
        local_only(request)
        return sessions.valid(request.cookies.get(COOKIE))

    if store is not None and queue is not None:
        from . import ui_board

        def model_settings() -> config.Settings:
            return (getattr(app.state, "settings", None)
                    or config.load_settings(require_supabase=False, desktop=True, home=home))

        ui_board.mount(app, store=store, queue=queue, signed_in=signed_in, cookie_ok=cookie_ok, headers=HEADERS, wake=wake,
                       events=events, model_settings=model_settings)
        from . import ui_canvas

        ui_canvas.mount(app, store=store, queue=queue, signed_in=signed_in, cookie_ok=cookie_ok, headers=HEADERS, wake=wake,
                        model_settings=model_settings)

    @app.post("/ui/session")
    def new_session(request: Request) -> dict:
        local_only(request)
        sent = (request.headers.get("X-JustCreate-Sync") or "").encode("latin-1", "replace")
        if not hmac.compare_digest(sent, token.encode("utf-8")):
            raise HTTPException(403, "missing app token")
        return {"path": f"/ui/open?code={sessions.code()}"}

    @app.get("/ui/open")
    def open_session(request: Request, code: str = ""):
        local_only(request)
        session = sessions.redeem(code)
        if session is None:
            return HTMLResponse(_page("This link has expired. Open JustCreate again from the Start menu."), 403,
                                headers=HEADERS)
        # The board (worker/ui_canvas.py) when it's built; settings, metrics and logs stay on /ui/.
        start = "/ui/board" if store is not None and (ui_canvas_dir() / "index.html").exists() else "/ui/"
        response = RedirectResponse(start, status_code=303, headers=HEADERS)
        response.set_cookie(COOKIE, session, httponly=True, samesite="strict", path="/ui")
        return response

    @app.get("/ui/")
    def index(request: Request):
        local_only(request)
        if not sessions.valid(request.cookies.get(COOKIE)):
            return HTMLResponse(_page("Open JustCreate from the Start menu (or the app) to see this page."), 401,
                                headers=HEADERS)
        return FileResponse(STATIC / "index.html", headers=HEADERS)

    @app.get("/ui/{name}")
    def static(name: str, request: Request):
        local_only(request)
        if name not in ("app.js", "board.js", "tools.js", "style.css"):
            raise HTTPException(404)
        return FileResponse(STATIC / name, headers=HEADERS)

    @app.get("/ui/api/state")
    def state(request: Request) -> dict:
        signed_in(request)
        saved = config.read_saved(home)
        settings = config.load_settings(require_supabase=False, desktop=True, home=home)
        keys = keychain.secrets()
        available = True
        try:
            keychain._keyring()
        except keychain.KeychainUnavailable:
            available = False
        return {
            "app": APP_NAME, "version": APP_VERSION, "home": str(home),
            "saved": saved,
            "keys": {name: keychain.hint(keys.get(name)) for name in keychain.SECRET_NAMES},
            "keychain": available,
            "gateway": {"url": saved.get("GATEWAY_URL"), "email": saved.get("GATEWAY_EMAIL"),
                        "signed_in": bool(saved.get("GATEWAY_URL") and keys.get("HF_API_KEY"))},
            "routing": {"analysis": settings.provider_for("analysis"), "spec": settings.provider_for("spec")},
            "crash": {"enabled": settings.crash_reports, "url_set": bool(settings.crash_report_url),
                      "pending": len(crash.pending(home / "crashes"))},
        }

    @app.post("/ui/api/settings")
    async def save_settings(request: Request) -> dict:
        signed_in(request)
        body = await _json(request)
        if set(body) - {"LLM_PROVIDER", "HF_BASE_URL", "HF_MODEL", "CRASH_REPORTS"}:
            raise HTTPException(400, "Unknown setting.")
        values: dict[str, str | None] = {}
        if "LLM_PROVIDER" in body:
            if body["LLM_PROVIDER"] not in PROVIDERS:
                raise HTTPException(400, "unknown provider")
            values["LLM_PROVIDER"] = body["LLM_PROVIDER"]
        if "HF_BASE_URL" in body:
            url = body["HF_BASE_URL"]
            if url is not None and not isinstance(url, str):
                raise HTTPException(400, "The model endpoint must be a URL.")
            url = (url or "").strip().rstrip("/")
            if url and not config.secure_url(url):
                raise HTTPException(400, "The model endpoint must start with https://")
            values["HF_BASE_URL"] = url
        if "HF_MODEL" in body:
            model = body["HF_MODEL"]
            if model is not None and (not isinstance(model, str) or len(model.strip()) > 200):
                raise HTTPException(400, "The model name must be text up to 200 characters.")
            values["HF_MODEL"] = model
        if "CRASH_REPORTS" in body:
            if not isinstance(body["CRASH_REPORTS"], bool):
                raise HTTPException(400, "Crash reporting must be true or false.")
            values["CRASH_REPORTS"] = "1" if body["CRASH_REPORTS"] else "0"
        if not values:
            return {"ok": True}
        config.save_settings(home, values)
        changed()
        log.info("settings changed: %s", ", ".join(sorted(values)) or "nothing")
        return {"ok": True}

    @app.get("/ui/api/chatgpt")
    def chatgpt_status(request: Request) -> dict:
        signed_in(request)
        return chatgpt.state()

    @app.post("/ui/api/chatgpt/connect")
    def chatgpt_connect(request: Request, new_account: bool = False) -> dict:
        signed_in(request)
        try:
            chatgpt.start(new_account=new_account)
        except keychain.KeychainUnavailable as err:
            raise HTTPException(409, "Unlock your system keychain before connecting ChatGPT.") from err
        except chatgpt_plan.PlanError as err:
            raise HTTPException(409, str(err)) from err
        return chatgpt.state()

    @app.post("/ui/api/chatgpt/disconnect")
    def chatgpt_disconnect(request: Request) -> dict:
        signed_in(request)
        try:
            confirmed = chatgpt.disconnect()
        except chatgpt_plan.PlanError as err:
            raise HTTPException(409, str(err)) from err
        return {"revoked": confirmed}

    @app.post("/ui/api/keys")
    async def save_key(request: Request):
        signed_in(request)
        body = await _json(request)
        name, value = body.get("name"), body.get("value")
        if name not in keychain.SECRET_NAMES or not isinstance(value, str) or len(value) > 500:
            raise HTTPException(400, "Provide a supported key name and a text value.")
        value = value.strip()
        try:
            keychain.set_secret(name, value)
        except keychain.KeychainUnavailable as err:
            return JSONResponse({"error": str(err)}, 503)
        logs.add_secret(value)
        changed()
        log.info("%s %s in the keychain", name, "saved" if value else "removed")
        return {"ok": True, "hint": keychain.hint(value or None)}

    @app.post("/ui/api/gateway/login")
    async def login(request: Request):
        signed_in(request)
        body = await _json(request)
        try:
            url = normalise_gateway(str(body.get("url") or ""))
            email = str(body.get("email") or "").strip()
            if not email or not body.get("password"):
                raise ValueError("Enter your email and password.")
            new_token = await _thread(gateway_login, url, email, str(body["password"]), http)
            keychain.set_secret("HF_API_KEY", new_token)
        except ValueError as err:
            return JSONResponse({"error": str(err)}, 400)
        except keychain.KeychainUnavailable as err:
            return JSONResponse({"error": str(err)}, 503)
        logs.add_secret(new_token)
        config.save_settings(home, {"GATEWAY_URL": url, "GATEWAY_EMAIL": email, "LLM_PROVIDER": "hf",
                                    "HF_BASE_URL": f"{url}/v1", "HF_MODEL": "justcreate"})
        changed()
        log.info("signed in to the gateway")
        return {"ok": True}

    @app.post("/ui/api/gateway/logout")
    async def logout(request: Request) -> dict:
        signed_in(request)
        saved = config.read_saved(home)
        current = keychain.get_secret("HF_API_KEY")
        if saved.get("GATEWAY_URL") and current:
            await _thread(gateway_logout, saved["GATEWAY_URL"], current, http)
        try:
            keychain.delete_secret("HF_API_KEY")
        except keychain.KeychainUnavailable:
            pass
        values: dict[str, str | None] = {"GATEWAY_URL": None, "GATEWAY_EMAIL": None}
        if saved.get("HF_BASE_URL", "").rstrip("/") == f"{saved.get('GATEWAY_URL', '')}/v1":
            values.update(HF_BASE_URL=None, HF_MODEL=None, LLM_PROVIDER=None)
        config.save_settings(home, values)
        changed()
        log.info("signed out of the gateway")
        return {"ok": True}

    @app.get("/ui/api/metrics")
    def get_metrics(request: Request) -> dict:
        signed_in(request)
        since = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * 86400))
        return {**metrics.snapshot(), "usage": store.usage(since) if store is not None else []}

    @app.get("/ui/api/logs")
    def get_logs(request: Request, level: str = "info", request_id: str = "", q: str = "", limit: int = 200) -> dict:
        signed_in(request)
        entries = logs.read(log_file, level=level, request_id=request_id or None, search=q or None,
                            limit=max(1, min(limit, 1000)))
        return {"file": str(log_file), "entries": entries}

    return sessions


MAX_BODY = 16_384  # settings, a key or a sign-in: never more


async def _json(request) -> dict:
    """The request's JSON object, refused over MAX_BODY bytes (checked while reading, not only by
    Content-Length)."""
    import json

    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        raise HTTPException(413, "request too large")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "request too large")
    try:
        body = json.loads(raw)
    except ValueError as err:
        raise HTTPException(400, "send JSON") from err
    if not isinstance(body, dict):
        raise HTTPException(400, "send a JSON object")
    return body


async def _thread(fn, *args):
    import anyio

    return await anyio.to_thread.run_sync(lambda: fn(*args))


def ui_canvas_dir() -> Path:
    from .ui_canvas import APP_DIR

    return APP_DIR


def _page(message: str) -> str:
    return (f"<!doctype html><meta charset=utf-8><title>{APP_NAME}</title>"
            f"<link rel=stylesheet href=/ui/style.css><main class=empty><h1>{APP_NAME}</h1><p>{message}</p></main>")


def _repaint(window: Any) -> None:
    """WebView2 in pywebview's window stays blank white after a minimize and restore until the
    control is shown again: hide and show it (on the window's UI thread)."""
    try:
        from System import Action  # pythonnet, which pywebview uses on Windows

        form = window.native
        view = getattr(form, "webview", None)
        if view is None:
            return

        def nudge() -> None:
            view.Visible = False
            view.Visible = True

        form.Invoke(Action(nudge))
    except Exception as err:  # noqa: BLE001 - cosmetic: never take the window down over it
        log.warning("couldn't repaint the app window: %s", err)


def open_window(url: str) -> bool:
    """Shows `url` in the app's own window (pywebview: WebView2 on Windows, WebKit on macOS) and
    returns when it is closed. False when there is no window toolkit (Linux, or WebView2 missing):
    the caller opens the browser instead."""
    try:
        import webview
    except ImportError:
        return False
    try:
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True  # store links etc. go to the browser
        # Off by default in pywebview: without it every Download button (design.md, board .zip,
        # colour tokens) does nothing. Files go to the Downloads folder.
        webview.settings["ALLOW_DOWNLOADS"] = True
        window = webview.create_window(APP_NAME, url, width=1360, height=880, min_size=(900, 600))
        if sys.platform == "win32":
            window.events.restored += lambda: _repaint(window)
        # private_mode: nothing kept between launches; every launch gets a new one-time link anyway.
        webview.start(gui="edgechromium" if sys.platform == "win32" else None, private_mode=True)
        return True
    except Exception as err:  # noqa: BLE001 - no WebView2 runtime etc.: the browser still works
        log.warning("couldn't open the app window, using the browser: %s", err)
        return False


def open_in_browser(info: dict, opener: Callable[[str], Any] | None = None) -> bool:
    """For a second launch: asks the running app (app.json `info`) for a one-time link and opens it
    in the app's own window (open_window), or in the browser when there is none."""
    import webbrowser

    base = f"http://127.0.0.1:{info['port']}"
    try:
        response = httpx.post(f"{base}/ui/session", headers={"X-JustCreate-Sync": info["token"]}, timeout=5.0,
                              trust_env=False)
        response.raise_for_status()
        path = response.json()["path"]
    except (httpx.HTTPError, ValueError, KeyError) as err:
        log.warning("couldn't open the settings page: %s", type(err).__name__)
        return False
    if opener is not None:
        opener(base + path)
    elif not open_window(base + path):
        webbrowser.open(base + path)
    return True
