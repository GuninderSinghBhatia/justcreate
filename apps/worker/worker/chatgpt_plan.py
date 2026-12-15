"""Local ChatGPT plan authorization and inference for desktop design.md jobs."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from . import keychain

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
TOKEN = f"{ISSUER}/api/accounts/oauth/token"
DYNAMIC = "dynamic_agent_client"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
CALLBACK = "/auth/callback"
VAULT_KEY = "CHATGPT_VAULT_KEY"
_lock = Lock()


class PlanError(RuntimeError):
    """A connection, model or usage issue the user can act on."""


def _vault(home: Path, value: dict | None = None) -> dict:
    from cryptography.fernet import Fernet, InvalidToken

    path = home / "chatgpt.enc"
    key = keychain.get_secret(VAULT_KEY)
    if value is None:
        if not key:
            return {}
        try:
            return json.loads(Fernet(key.encode()).decrypt(path.read_bytes()))
        except (FileNotFoundError, InvalidToken, ValueError):
            return {}
    if not key:
        key = Fernet.generate_key().decode()
        keychain.set_secret(VAULT_KEY, key)
    with NamedTemporaryFile(dir=home, delete=False) as tmp:
        pending = Path(tmp.name)
        tmp.write(Fernet(key.encode()).encrypt(json.dumps(value).encode()))
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return value


def _token(data: dict) -> dict:
    response = httpx.post(TOKEN, data={**data, "resource": RESOURCE}, timeout=15)
    if response.status_code in (400, 401, 403):
        raise PlanError("Sign in to ChatGPT again in Settings to use your plan.")
    response.raise_for_status()
    return response.json()


def _session(tokens: dict, previous: dict) -> dict:
    scopes = tokens.get("scope", previous.get("scope", ""))
    if PLAN_SCOPE not in scopes.split():
        raise PlanError("Allow ChatGPT plan usage when you sign in.")
    return {
        **previous,
        "access_token": tokens["access_token"],
        "refresh_token": tokens.get("refresh_token") or previous.get("refresh_token"),
        "expires_at": time.time() + int(tokens["expires_in"]),
        "scope": scopes,
    }


def _models(access_token: str) -> list[dict]:
    response = httpx.get(f"{RESOURCE}/models", headers={"Authorization": f"Bearer {access_token}"}, timeout=15)
    _check_response(response)
    return [
        {"id": item["slug"], "label": item.get("display_name") or item["slug"]}
        for item in response.json()["models"] if item.get("visibility") == "list" and item.get("slug")
    ]


def profile(home: Path) -> dict:
    with _lock:
        record = _vault(home)
    return {
        "connected": bool(record.get("access_token")),
        "email": record.get("email"),
        "models": record.get("models", []),
        "account": record.get("client_id"),
    }


class Login:
    def __init__(self, home: Path):
        self.home = home
        self.pending = False
        self.error: str | None = None

    def state(self) -> dict:
        state = profile(self.home)
        return {"pending": self.pending, "error": self.error, "connected": state["connected"],
                "email": state["email"], "has_models": bool(state["models"]), "registered": bool(state["account"])}

    def start(self, *, new_account: bool = False) -> None:
        with _lock:
            if self.pending:
                return
            keychain._keyring()
            record = _vault(self.home)
            if new_account and record.get("access_token"):
                raise PlanError("Disconnect your current ChatGPT account first.")
            if not record.get("host"):
                record = _vault(self.home, {**record, "host": f"urn:uuid:{uuid.uuid4()}"})
            if new_account:
                record = {"host": record["host"]}
            self.pending = True
            self.error = None
            Thread(target=self._connect, args=(record,), daemon=True).start()

    def _connect(self, record: dict) -> None:
        try:
            client_id, tokens, nonce = _authorize(record)
            import jwt

            discovery = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=15)
            discovery.raise_for_status()
            jwks_uri = discovery.json()["jwks_uri"]
            if not jwks_uri.startswith(f"{ISSUER}/"):
                raise PlanError("ChatGPT returned an unexpected signing-key address.")
            id_token = tokens["id_token"]
            key = jwt.PyJWKClient(jwks_uri, timeout=15).get_signing_key_from_jwt(id_token).key
            claims = jwt.decode(id_token, key, algorithms=["RS256"], audience=client_id, issuer=ISSUER,
                                options={"require": ["exp", "sub", "nonce"]})
            if claims["nonce"] != nonce or (record.get("sub") and record["sub"] != claims["sub"]):
                raise PlanError("ChatGPT sign-in returned a different account or session.")
            session = _session(tokens, {
                "host": record["host"], "client_id": client_id, "sub": claims["sub"],
                "email": claims.get("email"), "id_token": id_token,
            })
            session["models"] = _models(session["access_token"])
            with _lock:
                _vault(self.home, session)
        except PlanError as err:
            self.error = str(err)
        except Exception:
            self.error = "Couldn't connect to ChatGPT. Check your connection and try again."
        finally:
            with _lock:
                self.pending = False

    def disconnect(self) -> bool:
        with _lock:
            if self.pending:
                raise PlanError("Wait for the current ChatGPT sign-in to finish.")
            record = _vault(self.home)
            confirmed = not record.get("refresh_token")
            try:
                if not confirmed:
                    discovery = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=8)
                    discovery.raise_for_status()
                    endpoint = discovery.json()["revocation_endpoint"]
                    if endpoint.startswith(f"{ISSUER}/"):
                        response = httpx.post(endpoint, data={"token": record["refresh_token"],
                                              "token_type_hint": "refresh_token", "client_id": record["client_id"]}, timeout=8)
                        confirmed = response.status_code == 200
            except (httpx.HTTPError, ValueError, KeyError):
                pass
            if record:
                _vault(self.home, {k: record[k] for k in ("host", "client_id", "sub", "email") if k in record})
            self.error = None
            return confirmed


def _authorize(record: dict) -> tuple[str, dict, str]:
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    issued = record.get("client_id")
    callback: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(3)

        def log_message(self, *_args):
            pass  # OAuth codes must stay out of access logs.

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            supplied = query.get("state", [""])[0]
            valid = (self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"
                     and url.path == CALLBACK and supplied.isascii() and hmac.compare_digest(supplied, state))
            if valid:
                callback.update({k: v[0] for k, v in query.items()})
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Return to JustCreate to see your sign-in status." if valid else b"Invalid sign-in callback.")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 1
        redirect = f"http://127.0.0.1:{server.server_port}{CALLBACK}"
        params = {
            "client_id": issued or DYNAMIC, "ext_agent_host_id": record["host"],
            "response_type": "code", "redirect_uri": redirect, "resource": RESOURCE,
            "scope": f"openid profile email offline_access resource.invoke {PLAN_SCOPE}",
            "state": state, "nonce": nonce, "code_challenge_method": "S256", "code_challenge": challenge,
        }
        if not issued:
            params["agent_name_hint"] = "JustCreate"
        elif record.get("id_token"):
            params["id_token_hint"] = record["id_token"]
        if not webbrowser.open(f"{ISSUER}/api/accounts/authorize?{urlencode(params)}"):
            raise PlanError("Couldn't open your browser to sign in to ChatGPT.")
        deadline = time.monotonic() + 180
        while not callback and time.monotonic() < deadline:
            server.handle_request()
    if not callback:
        raise PlanError("ChatGPT sign-in timed out. Try again.")
    if callback.get("error") or not callback.get("code"):
        raise PlanError("ChatGPT sign-in was cancelled or plan access was declined.")
    client_id = callback.get("client_id") or issued
    if not client_id or client_id == DYNAMIC or (issued and issued != client_id):
        raise PlanError("ChatGPT returned an unexpected registration. Try signing in again.")
    return client_id, _token({"grant_type": "authorization_code", "client_id": client_id, "code": callback["code"],
                              "code_verifier": verifier, "redirect_uri": redirect}), nonce


def _access(home: Path, account: str, model: str) -> str:
    with _lock:
        record = _vault(home)
        if not record.get("access_token") or account != record.get("client_id"):
            raise PlanError("Connect your ChatGPT plan in Settings and queue generation again.")
        if model not in {m["id"] for m in record["models"]}:
            raise PlanError("Choose a model available on your ChatGPT plan.")
        if record["expires_at"] <= time.time() + 60:
            if not record.get("refresh_token"):
                raise PlanError("Sign in to ChatGPT again in Settings to use your plan.")
            tokens = _token({"grant_type": "refresh_token", "client_id": account,
                             "refresh_token": record["refresh_token"]})
            record = _vault(home, _session(tokens, record))
        return record["access_token"]


def _check_response(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        raise PlanError("Check your ChatGPT plan permission or sign in again in Settings.")
    if response.status_code == 429:
        raise PlanError("ChatGPT usage is temporarily limited. Check Manage usage in Settings.")
    response.raise_for_status()


def complete(home: Path, account: str, model: str, system: str, content: list[dict], timeout, on_text=None) -> str:
    token = _access(home, account, model)
    body = {"model": model, "instructions": system, "input": [{"role": "user", "content": content}],
            "store": False, "stream": True}
    chunks = []
    with httpx.stream("POST", f"{RESOURCE}/responses", json=body, timeout=timeout,
                      headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}) as response:
        _check_response(response)
        for line in response.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            event = json.loads(data)
            kind = event.get("type")
            if kind == "response.output_text.delta":
                chunks.append(event["delta"])
                if on_text:
                    on_text("".join(chunks))
            elif kind == "response.completed":
                return "".join(chunks)
            elif kind in ("response.failed", "response.incomplete", "error"):
                error = (event.get("response") or {}).get("error") or event
                if error.get("code") in ("subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"):
                    raise PlanError("ChatGPT plan usage is unavailable. Check Manage usage in Settings.")
                raise RuntimeError("ChatGPT couldn't complete the document.")
    raise RuntimeError("The ChatGPT response ended before completion.")
