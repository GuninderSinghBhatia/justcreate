"""The board page's API, inside the desktop app's own page (worker/ui.py: same session cookie,
loopback Host and X-JustCreate-UI checks on every call).

    GET  /ui/api/boards                         boards + image counts
    POST /ui/api/boards                         {name} → new board
    POST /ui/api/boards/{id}/rename | /delete
    GET  /ui/api/boards/{id}                    images, clusters, design.md versions, open jobs
    POST /ui/api/boards/{id}/cluster            re-cluster now
    POST /ui/api/boards/{id}/spec               {cluster_id?, fresh?} → write design.md
    GET  /ui/api/boards/{id}/spec?cluster_id=   the latest design.md
    GET  /ui/api/boards/{id}/export             the board as a .zip (board.json + images)
    GET  /ui/api/images/{id}                    analysis, measured values, its DESIGN.md
    POST /ui/api/images/{id}/move | /delete | /design {fresh?}
    POST /ui/api/clusters/{id}                  {status: accepted|rejected|suggested, name?}
    GET  /ui/api/jobs                           the job panel; POST /ui/api/jobs/{id}/retry
    GET  /ui/img/{id}[?full=1]                  the card image (session cookie only: <img> can't send headers)
    GET  /ui/api/events                         server-sent: image.saved, job.finished (session cookie only:
                                                EventSource can't send headers either)

Everything goes through the same tables the job handlers use (worker/localdb.py).
"""

from __future__ import annotations

import json
import queue as queue_mod
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from . import chatgpt_plan, design as image_design, generation, llm
from .config import Settings
from .localdb import LOCAL_USER, LocalDB
from .queue import PRIORITY_USER, QueueFull
from .store import NotFound

NAME_MAX = 120
EVENTS_KEEPALIVE = 15.0
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}  # as worker/ui.py


def mount(app: Any, *, store, queue, signed_in: Callable[[Request], None], cookie_ok: Callable[[Request], bool],
          headers: dict, model_settings: Callable[[], Settings], wake: Callable[[], None] | None = None, events=None,
          keepalive: float = EVENTS_KEEPALIVE) -> None:
    db = LocalDB(store)

    def nudge() -> None:
        if wake:
            wake()

    def board_or_404(board_id: str) -> dict:
        try:
            return store.board(board_id)
        except NotFound as err:
            raise HTTPException(404, "no such board") from err

    def image_or_404(image_id: str) -> dict:
        try:
            return store.image(image_id)
        except NotFound as err:
            raise HTTPException(404, "no such image") from err

    def enqueue(kind: str, **kw) -> dict:
        try:
            status = queue.enqueue(LOCAL_USER, kind, priority=PRIORITY_USER, **kw)
        except QueueFull as err:  # never for user-clicked jobs, but a queue may say so
            raise HTTPException(503, str(err)) from err
        nudge()
        return {"ok": True, "status": status}

    # ---------- boards ----------

    @app.get("/ui/api/boards")
    def boards(request: Request) -> dict:
        signed_in(request)
        return {"boards": [{k: b[k] for k in ("id", "name", "is_inbox", "image_count", "created_at")} for b in store.boards()]}

    @app.post("/ui/api/boards")
    async def new_board(request: Request) -> dict:
        signed_in(request)
        body = await _body(request)
        return {"board": store.create_board(_name(body.get("name")))}

    @app.post("/ui/api/boards/{board_id}/rename")
    async def rename(board_id: str, request: Request) -> dict:
        signed_in(request)
        body = await _body(request)
        board_or_404(board_id)
        store.rename_board(board_id, _name(body.get("name")))
        return {"ok": True}

    @app.post("/ui/api/boards/{board_id}/delete")
    def delete_board(board_id: str, request: Request) -> dict:
        signed_in(request)
        board_or_404(board_id)
        try:
            store.delete_board(board_id)
        except ValueError as err:
            raise HTTPException(400, str(err)) from err
        return {"ok": True}

    @app.get("/ui/api/boards/{board_id}")
    def board(board_id: str, request: Request) -> dict:
        signed_in(request)
        b = board_or_404(board_id)
        images = store.images(board_id)
        ids = [i["id"] for i in images]
        analyses = {a["reference_id"]: a for a in db.select("analyses", {
            "reference_id": "in.(" + ",".join(ids) + ")", "select": "reference_id,caption,tags,palette,model_version"})} if ids else {}
        designs = {d["reference_id"] for d in db.select("image_designs", {
            "reference_id": "in.(" + ",".join(ids) + ")", "select": "reference_id"})} if ids else set()
        clusters = db.select("clusters", {"board_id": f"eq.{board_id}",
                                          "select": "id,name,summary,status,source,cluster_members(reference_id,score)"})
        specs = db.select("design_specs", {"board_id": f"eq.{board_id}", "select": "version,kind,sources,created_at",
                                           "order": "version.desc"})
        return {
            "board": {k: b[k] for k in ("id", "name", "is_inbox", "clustered_at")},
            "images": [{
                "id": i["id"], "title": i.get("page_title") or i.get("alt_text"), "page_url": i.get("page_url"),
                "width": i.get("width"), "height": i.get("height"),
                "analysed": i["id"] in analyses,
                "caption": (analyses.get(i["id"]) or {}).get("caption"),
                "tags": ((analyses.get(i["id"]) or {}).get("tags") or [])[:6],
                "palette": ((analyses.get(i["id"]) or {}).get("palette") or [])[:6],
                "fallback": (analyses.get(i["id"]) or {}).get("model_version") == "heuristic-v1",
                "has_design": i["id"] in designs,
            } for i in images],
            "clusters": [{"id": c["id"], "name": c["name"], "summary": c.get("summary"), "status": c["status"],
                          "source": c["source"],
                          "image_ids": [m["reference_id"] for m in sorted(c["cluster_members"], key=lambda m: -m["score"])]}
                         for c in clusters],
            "specs": [{"version": s["version"], "kind": s["kind"], "cluster_id": (s.get("sources") or {}).get("cluster_id"),
                       "model": (s.get("sources") or {}).get("model"), "created_at": s.get("created_at")} for s in specs],
        }

    @app.post("/ui/api/boards/{board_id}/cluster")
    def cluster(board_id: str, request: Request) -> dict:
        signed_in(request)
        board_or_404(board_id)
        return enqueue("cluster", board_id=board_id)

    @app.post("/ui/api/boards/{board_id}/spec")
    async def write_spec(board_id: str, request: Request) -> dict:
        signed_in(request)
        body = await _body(request)
        board_or_404(board_id)
        params: dict[str, Any] = {}
        if body.get("cluster_id"):
            if not db.select("clusters", {"id": f"eq.{body['cluster_id']}", "board_id": f"eq.{board_id}", "select": "id"}):
                raise HTTPException(404, "no such cluster")
            params["cluster_id"] = str(body["cluster_id"])
        if body.get("fresh"):
            params["fresh"] = True
        return enqueue("spec", board_id=board_id, params=params)

    @app.get("/ui/api/boards/{board_id}/spec")
    def read_spec(board_id: str, request: Request, cluster_id: str = "") -> dict:
        signed_in(request)
        board_or_404(board_id)
        from .spec import latest_spec

        spec = latest_spec(db, board_id, cluster_id or None)
        return {"spec": spec}

    @app.get("/ui/api/boards/{board_id}/export")
    def export(board_id: str, request: Request):
        signed_in(request)
        b = board_or_404(board_id)
        folder = Path(tempfile.mkdtemp(prefix="justcreate-export-"))
        path = store.export_board(board_id, folder / "board.zip")
        name = "".join(ch if ch.isalnum() or ch in "-_ " else "_" for ch in b["name"]).strip() or "board"
        return FileResponse(path, media_type="application/zip", filename=f"{name}.zip", headers=headers,
                            background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True))

    # ---------- images ----------

    @app.get("/ui/api/images/{image_id}")
    def image(image_id: str, request: Request) -> dict:
        signed_in(request)
        i = image_or_404(image_id)
        analysis = db.select("analyses", {"reference_id": f"eq.{image_id}", "limit": "1",
                                          "select": "caption,summary,tags,mood,palette,fonts,model_version,observed,inferred"})
        a = analysis[0] if analysis else None
        design = db.select("image_designs", {"reference_id": f"eq.{image_id}", "select": "markdown,model,kind,fallback_from,updated_at", "limit": "1"})
        settings = model_settings()
        _, models = generation.catalog(settings, store.home)
        default_routes = image_design.routes(settings)
        job = _open_job(queue, "design", image_id) or _open_job(queue, "analyze", image_id)
        error = None
        if not job:
            latest = max((j for j in queue.recent(100) if j["kind"] == "design" and j["reference_id"] == image_id),
                         key=lambda j: j["created_at"], default=None)
            if latest and latest["status"] == "failed":
                error = latest.get("error")
        return {
            "image": {k: i.get(k) for k in ("id", "board_id", "page_title", "page_url", "source_url", "alt_text", "width",
                                             "height", "created_at")},
            "analysis": None if a is None else {
                **{k: a.get(k) for k in ("caption", "summary", "tags", "mood", "palette", "fonts", "model_version")},
                "measured": (a.get("observed") or {}).get("measured"),
                "styles": (a.get("inferred") or {}).get("styles") or [],
            },
            "design": design[0] if design else None,
            "generationModels": models,
            "defaultModel": default_routes[0].model if default_routes else None,
            "job": job,
            "designError": error,
        }

    @app.post("/ui/api/images/{image_id}/move")
    async def move(image_id: str, request: Request) -> dict:
        signed_in(request)
        body = await _body(request)
        image_or_404(image_id)
        board_or_404(str(body.get("board_id") or ""))
        store.move_image(image_id, body["board_id"])
        return {"ok": True}

    @app.post("/ui/api/images/{image_id}/delete")
    def delete_image(image_id: str, request: Request) -> dict:
        signed_in(request)
        image_or_404(image_id)
        store.delete_image(image_id)
        return {"ok": True}

    @app.post("/ui/api/images/{image_id}/design")
    async def write_design(image_id: str, request: Request) -> dict:
        signed_in(request)
        body = await _body(request)
        image_or_404(image_id)
        params = {"fresh": True, "nonce": str(time.time())} if body.get("fresh") else {}
        try:
            from .ui import _thread

            params.update(await _thread(generation.params, model_settings(), store.home, body.get("model")))
        except chatgpt_plan.PlanError as err:
            raise HTTPException(400, str(err)) from err
        return enqueue("design", reference_id=image_id, params=params)

    @app.get("/ui/img/{image_id}")
    def image_file(image_id: str, request: Request, full: int = 0):
        if not cookie_ok(request):
            raise HTTPException(401)
        i = image_or_404(image_id)
        rel = i["path"] if full or not i.get("thumbnail") else i["thumbnail"]
        file = (store.home / rel).resolve()
        if store.home.resolve() not in file.parents or not file.exists():
            raise HTTPException(404)
        media = i["mime"] if rel == i["path"] else "image/webp"
        return FileResponse(file, media_type=media, headers={**headers, "Cache-Control": "private, max-age=86400"})

    # ---------- clusters ----------

    @app.post("/ui/api/clusters/{cluster_id}")
    async def edit_cluster(cluster_id: str, request: Request) -> dict:
        signed_in(request)
        body = await _body(request)
        if not db.select("clusters", {"id": f"eq.{cluster_id}", "select": "id"}):
            raise HTTPException(404, "no such cluster")
        values: dict[str, Any] = {}
        if "status" in body:
            if body["status"] not in ("accepted", "rejected", "suggested"):
                raise HTTPException(400, "unknown status")
            values["status"] = body["status"]
        if "name" in body:
            values["name"] = _name(body["name"])
        if values:
            db.update("clusters", {"id": f"eq.{cluster_id}"}, values)
        return {"ok": True}

    # ---------- jobs ----------

    @app.get("/ui/api/jobs")
    def jobs(request: Request) -> dict:
        signed_in(request)
        out = []
        for j in queue.recent(40):
            out.append({k: j.get(k) for k in ("id", "kind", "reference_id", "board_id", "status", "attempts", "error",
                                               "created_at", "updated_at")}
                       | {"params": {k: v for k, v in (j.get("params") or {}).items() if k in ("cluster_id", "fresh")},
                          "partial": j.get("partial") if j["status"] == "running" else None})
        # The fine-tuned model's endpoint: "warming" while a scaled-to-zero endpoint starts (minutes).
        return {"jobs": out, "counts": queue.counts(), "model": llm.endpoint_status()}

    @app.get("/ui/api/events")
    def board_events(request: Request) -> StreamingResponse:
        """The board's live view: a new capture shows within a second instead of at the next poll."""
        if not cookie_ok(request):
            raise HTTPException(401)
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).hostname not in LOOPBACK_HOSTS:
            raise HTTPException(403, "cross-site request")
        if events is None:
            raise HTTPException(404, "no live events here")
        listener = events.subscribe()

        def stream():
            try:
                yield "retry: 3000\n\n"
                while True:
                    try:
                        event = listener.get(timeout=keepalive)
                    except queue_mod.Empty:
                        yield ": keep-alive\n\n"
                        continue
                    yield f"event: {event['type']}\ndata: {json.dumps(_public(event))}\n\n"
            finally:
                events.unsubscribe(listener)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={**headers, "Cache-Control": "no-store"})

    @app.post("/ui/api/jobs/{job_id}/retry")
    def retry(job_id: str, request: Request) -> dict:
        signed_in(request)
        status = queue.retry(job_id)
        if status == "not-found":
            raise HTTPException(404, "no such job")
        nudge()
        return {"ok": status == "queued", "status": status}


def _public(event: dict) -> dict:
    """What the page needs from an event: ids and states, never file paths or page text."""
    image = event.get("image") or {}
    out = {k: event.get(k) for k in ("type", "board_id", "reference_id", "kind", "status") if event.get(k) is not None}
    if image.get("id"):
        out["image_id"] = image["id"]
    return out


def _open_job(queue, kind: str, reference_id: str) -> dict | None:
    if not queue.has_open(kind, [reference_id]):
        return None
    for j in queue.recent(100):
        if j["kind"] == kind and j["reference_id"] == reference_id and j["status"] in ("pending", "running"):
            return {"id": j["id"], "kind": kind, "status": j["status"], "partial": j.get("partial"),
                    "model": (j.get("params") or {}).get("spec_model")}
    return None


def _name(value: Any) -> str:
    text = " ".join(str(value or "").split())[:NAME_MAX]
    if not text:
        raise HTTPException(400, "give it a name")
    return text


async def _body(request: Request) -> dict:
    from .ui import _json

    if not int(request.headers.get("content-length") or 0):
        return {}
    return await _json(request)
