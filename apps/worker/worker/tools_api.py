"""HTTP routes for the Color Tool and Font Tool on the desktop app (worker/tools.py).

    POST /tools/color     {"image": "<base64 or data: URL>", "region"?: [x0, y0, x1, y1], "k"?: 8, "dom"?: {...}}
    POST /tools/font      {"image": ..., "region"?: [...], "dom"?: {...}}
    POST /tools/pick      {"image": ..., "x": 10, "y": 20, "radius"?: 0}
    POST /tools/contrast  {"a": "#111111", "b": "#ffffff"}
    POST /tools/palette   {"palettes": [[{"hex", "pct"}], ...], "k"?: 12}      # one board palette
    POST /tools/export    {"roles": {...}, "palette"?: [...], "format": "css" | "tailwind" | "json" | "ase"}

Who may call them, same rules as the rest of the app (sync.py, ui.py): a loopback Host header
(DNS rebinding), and either
  - X-JustCreate-Sync: <the per-run token from app.json>: the MCP server and the native messaging
    host, i.e. something that can read the user's own files; or
  - under /ui/api/tools/*: the UI's session cookie + X-JustCreate-UI: 1 (the Tools panel).

Images come as base64 JSON rather than multipart: it is what the native host already sends, and it
needs no form parser. At most MAX_BODY bytes; image size limits are in tools.load_image.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from . import tools

log = logging.getLogger("worker.tools_api")

MAX_BODY = 40 * 1024 * 1024  # a 30 MB image as base64
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TOKEN_HEADER = "x-justcreate-sync"
EXPORT_TYPES = {"css": "text/css", "tailwind": "text/javascript", "json": "application/json",
                "ase": "application/octet-stream"}


def decode_image(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        raise tools.ToolError("image: send the image as base64 (or a data: URL)")
    if value.startswith("data:"):
        _, _, value = value.partition(",")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as err:
        raise tools.ToolError("image is not base64") from err


def run(name: str, body: dict) -> Any:
    """One tool call from a parsed JSON body. ToolError for bad input."""
    if name == "contrast":
        return tools.contrast(body.get("a"), body.get("b"))
    if name == "palette":
        palettes = body.get("palettes")
        if not isinstance(palettes, list) or not all(isinstance(p, list) for p in palettes) or len(palettes) > 1000:
            raise tools.ToolError("palettes: a list of palettes, each a list of {hex, pct}")
        return {"palette": tools.merge_palettes(palettes, k=_int(body.get("k"), 12, 1, 48))}
    if name == "export":
        fmt = str(body.get("format") or "css")
        roles = body.get("roles") if isinstance(body.get("roles"), dict) else {}
        palette = body.get("palette") if isinstance(body.get("palette"), list) else []
        return tools.export({str(k): str(v).lower() for k, v in roles.items()},
                            [p for p in palette if isinstance(p, dict)], fmt)
    image = tools.load_image(decode_image(body.get("image")))
    region = body.get("region")
    if name == "color":
        return tools.color_tool(image, region, k=_int(body.get("k"), 8, 1, 16), dom=body.get("dom"))
    if name == "font":
        return tools.font_tool(image, region, dom=body.get("dom"))
    if name == "pick":
        try:
            x, y = float(body["x"]), float(body["y"])
        except (KeyError, TypeError, ValueError) as err:
            raise tools.ToolError("pick needs x and y") from err
        return tools.pick(image, x, y, radius=_int(body.get("radius"), 0, 0, 50))
    raise tools.ToolError(f"unknown tool {name[:20]!r}")


def _int(value: Any, default: int, lo: int, hi: int) -> int:
    if value is None:
        return default
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


NAMES = ("color", "font", "pick", "contrast", "palette", "export")


def mount(app: Any, *, token: str, sessions=None) -> None:
    """Adds /tools/* (token) and, with `sessions` (ui.Sessions), /ui/api/tools/* (the UI's session)."""
    from .ui import COOKIE, UI_HEADER

    def local_only(request: Request) -> None:
        host = urlsplit("//" + (request.headers.get("host") or "")).hostname
        if host not in LOOPBACK_HOSTS:
            raise HTTPException(403, "local requests only")

    def by_token(request: Request) -> None:
        local_only(request)
        sent = (request.headers.get(TOKEN_HEADER) or "").encode("latin-1", "replace")
        if not hmac.compare_digest(sent, token.encode("utf-8")):
            raise HTTPException(403, f"missing {TOKEN_HEADER} header (the token in app.json)")

    def by_session(request: Request) -> None:
        local_only(request)
        if sessions is None or request.headers.get(UI_HEADER) != "1" or not sessions.valid(request.cookies.get(COOKIE)):
            raise HTTPException(401, "open JustCreate from the Start menu (or the app) to use this page")
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).hostname not in LOOPBACK_HOSTS | {"[::1]"}:
            raise HTTPException(403, "cross-site request")

    async def handle(name: str, request: Request):
        if name not in NAMES:
            raise HTTPException(404)
        body = await _json(request)
        try:
            import anyio

            result = await anyio.to_thread.run_sync(lambda: run(name, body))  # OCR and k-means: off the event loop
        except tools.ToolError as err:
            return JSONResponse({"error": str(err)}, 400)
        except Exception:  # noqa: BLE001
            log.exception("tool %s failed", name)
            return JSONResponse({"error": "the tool failed on this image"}, 500)
        if name == "export":
            fmt = str(body.get("format") or "css")
            data = result if isinstance(result, bytes) else result.encode("utf-8")
            return Response(data, media_type=EXPORT_TYPES.get(fmt, "text/plain"),
                            headers={"content-disposition": f'attachment; filename="colors.{_ext(fmt)}"'})
        return result

    @app.post("/tools/{name}")
    async def tool_by_token(name: str, request: Request):
        by_token(request)
        return await handle(name, request)

    @app.post("/ui/api/tools/{name}")
    async def tool_by_session(name: str, request: Request):
        by_session(request)
        return await handle(name, request)


def _ext(fmt: str) -> str:
    return {"tailwind": "js", "css": "css", "json": "json", "ase": "ase"}.get(fmt, "txt")


async def _json(request: Request) -> dict:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY:
        raise HTTPException(413, "request too large")
    raw = bytearray()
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
