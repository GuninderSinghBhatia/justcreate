"""The canvas board: the web app's board (apps/web: Excalidraw canvas, grid, clusters, design.md)
built for the desktop app by apps/desktop-board into worker/ui_board_app/, and the local API it
calls in place of Supabase and the web app's server actions. Same session cookie, loopback Host and
X-JustCreate-UI checks as the rest of the page (worker/ui.py).

    GET  /ui/board, /ui/board/spec              the page (its files: /ui/board/<file>)
    GET  /ui/api/canvas?board=                  board + scene, items, references, clusters, boards
    PUT  /ui/api/canvas/{board_id}              save the scene and which images are on it
    GET  /ui/api/library?q=                     every saved image (the References sidebar)
    GET  /ui/api/spec-page?board=&c=&v=         what the design.md page shows
    POST /ui/api/act/{name}                     {args: [...]}: the web app's server actions
    POST /ui/api/upload?board=                  an image dropped or pasted on the board (raw bytes)

A board shows its images that are on it (images.on_board); one taken off the canvas stays in the
library and can be put back from the References sidebar, as on the web app.
"""

from __future__ import annotations

import base64
import json
import random
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import chatgpt_plan, generation, spec
from .config import Settings
from .localdb import LOCAL_USER, LocalDB
from .queue import PRIORITY_USER, QueueFull
from .store import NotFound

APP_DIR = Path(__file__).with_name("ui_board_app")
# Excalidraw: inline styles, images as data:/blob: URLs, its fonts from this app (EXCALIDRAW_ASSET_PATH).
PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "font-src 'self' data:; connect-src 'self' data: blob:; worker-src 'self' blob:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
MAX_SCENE = 5 * 1024 * 1024
MAX_ELEMENTS = 20_000
MAX_UPLOAD = 50 * 1024 * 1024
CARD_WIDTH, GAP, SPREAD, TRIES = 280, 24, 5 * (280 + 24), 120
SPEC_SECTIONS = ("direction", "palette", "typography", "layout", "imagery", "components", "effects", "motion", "responsive",
                 "guardrails", "implementation")
ANALYSIS = "reference_id,caption,tags,palette,mood,components,effects,fonts,styles:inferred->styles"


class UserError(Exception):
    """Shown to the user, as the web app's `{ error }` action results."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def card_size(width: Any, height: Any) -> tuple[int, int]:
    """packages/shared cardSize: fixed width, height from the aspect ratio (clamped)."""
    ratio = (height / width) if width and height else 0.75
    return CARD_WIDTH, round(min(max(CARD_WIDTH * ratio, 120), 900))


def free_spot(boxes: list[dict], w: float, h: float, rng: random.Random = random) -> tuple[int, int]:
    """apps/web lib/boards.ts freeSpot: a random free place near the top, moodboard-style."""
    def overlaps(a: dict, b: dict) -> bool:
        return (a["x"] < b["x"] + b["w"] + GAP and b["x"] < a["x"] + a["w"] + GAP
                and a["y"] < b["y"] + b["h"] + GAP and b["y"] < a["y"] + a["h"] + GAP)

    left = min((b["x"] for b in boxes), default=0)
    top = min((b["y"] for b in boxes), default=0)
    bottom = max((b["y"] + b["h"] for b in boxes), default=0)
    best = None
    for _ in range(TRIES):
        x = round(left + rng.random() * (SPREAD - w))
        y = round(top + rng.random() * (bottom - top + h))
        if any(overlaps(b, {"x": x, "y": y, "w": w, "h": h}) for b in boxes):
            continue
        score = y + rng.random() * 240
        if best is None or score < best[2]:
            best = (x, y, score)
    if best:
        return best[0], best[1]
    return round(left + rng.random() * (SPREAD - w)), round(bottom + GAP + rng.random() * 60)


def mount(app: Any, *, store, queue, signed_in: Callable[[Request], None], cookie_ok: Callable[[Request], bool],
          headers: dict, model_settings: Callable[[], Settings], wake: Callable[[], None] | None = None,
          app_dir: Path = APP_DIR) -> None:
    db = LocalDB(store)
    page_headers = {**headers, "Content-Security-Policy": PAGE_CSP}

    # ---------- helpers ----------

    def board_or_404(board_id: str) -> dict:
        try:
            return store.board(board_id)
        except NotFound as err:
            raise HTTPException(404, "no such board") from err

    def current_board(board_id: str | None) -> dict:
        """The board asked for, else the Inbox (where captures land)."""
        return board_or_404(board_id) if board_id else store.inbox()

    def on_board(board_id: str) -> list[dict]:
        return store.query("select * from images where board_id = ? and on_board = 1 order by sort_order, created_at",
                           (board_id,))

    def views(images: list[dict]) -> list[dict]:
        """apps/web lib/references.ts toViews: references with image URLs and their analysis."""
        if not images:
            return []
        ids = [i["id"] for i in images]
        analyses = {a.pop("reference_id"): a for a in db.select("analyses", {
            "reference_id": "in.(" + ",".join(ids) + ")", "select": ANALYSIS})}
        out = []
        for i in images:
            ref = db._reference(i)
            ref["metadata"] = {**ref["metadata"], **({"width": i["width"], "height": i["height"]} if i.get("width") else {})}
            ref["imageUrl"] = f"/ui/img/{i['id']}"
            ref["fileUrl"] = f"/ui/img/{i['id']}?full=1"
            ref["analysis"] = analyses.get(i["id"])
            out.append(ref)
        return out

    def items(board_id: str, images: list[dict]) -> list[dict]:
        """Each image's place on the canvas; images without one (new captures) get a free spot."""
        placed = {r["image_id"]: r for r in store.query(
            "select c.* from canvas_items c join images i on i.id = c.image_id where i.board_id = ?", (board_id,))}
        boxes = [dict(p) for p in placed.values()]
        out = []
        for i in images:
            p = placed.get(i["id"])
            if p is None:
                w, h = card_size(i.get("width"), i.get("height"))
                scale = 0.85 + random.random() * 0.4
                w, h = round(w * scale), round(h * scale)
                x, y = free_spot(boxes, w, h)
                p = {"image_id": i["id"], "x": x, "y": y, "w": w, "h": h, "z": 0}
                boxes.append(p)
                store.execute("insert or ignore into canvas_items (image_id, x, y, w, h, z) values (?, ?, ?, ?, ?, ?)",
                              (i["id"], x, y, w, h, 0))
            out.append({"board_id": board_id, "reference_id": i["id"], "x": p["x"], "y": p["y"], "w": p["w"],
                        "h": p["h"], "z": p["z"]})
        return out

    def enqueue(kind: str, **kw) -> str:
        try:
            status = queue.enqueue(LOCAL_USER, kind, priority=PRIORITY_USER, **kw)
        except QueueFull as err:
            raise UserError(str(err)) from err
        if wake:
            wake()
        return status

    def open_jobs(kind: str, board_id: str) -> list[dict]:
        found = [j for j in queue.recent(200) if j["kind"] == kind and j.get("board_id") == board_id]
        return sorted(found, key=lambda j: j.get("created_at") or "", reverse=True)  # newest first

    def board_json(b: dict) -> dict:
        doc = store.query("select document from board_canvas where board_id = ?", (b["id"],))
        return {"id": b["id"], "user_id": LOCAL_USER, "name": b["name"], "description": None,
                "document": json.loads(doc[0]["document"]) if doc else None, "cover_reference_id": None,
                "clustered_at": b.get("clustered_at"), "created_at": b["created_at"], "updated_at": b["updated_at"],
                "is_inbox": bool(b.get("is_inbox"))}

    def own_cluster(cluster_id: str, board_id: str | None = None) -> dict:
        params = {"id": f"eq.{cluster_id}", "select": "*"}
        if board_id:
            params["board_id"] = f"eq.{board_id}"
        found = db.select("clusters", params)
        if not found:
            raise UserError("Cluster not found")
        return found[0]

    def image_ids(value: Any) -> list[str]:
        ids = [str(v) for v in (value if isinstance(value, list) else []) if isinstance(v, str)]
        known = {r["id"] for r in store.query("select id from images")} if ids else set()
        return list(dict.fromkeys(i for i in ids if i in known))

    # ---------- the page ----------

    @app.get("/board")
    @app.get("/board/spec")
    def plain_links(request: Request):
        """Links in the board's own code that point at the web app's paths."""
        return RedirectResponse("/ui" + request.url.path + (f"?{request.url.query}" if request.url.query else ""), 303)

    @app.get("/ui/board")
    @app.get("/ui/board/spec")
    def page(request: Request):
        if not cookie_ok(request):
            return HTMLResponse("<!doctype html><meta charset=utf-8><title>JustCreate</title>"
                                "<p>Open JustCreate from the Start menu (or the app) to see this page.</p>", 401,
                                headers=headers)
        index = app_dir / "index.html"
        if not index.exists():
            raise HTTPException(404, "the board page isn't built (apps/desktop-board: npm run build)")
        return FileResponse(index, headers=page_headers)

    @app.get("/ui/board/{rest:path}")
    def page_file(rest: str, request: Request):
        if not cookie_ok(request):
            raise HTTPException(401)
        root = app_dir.resolve()
        file = (root / rest).resolve()
        if root not in file.parents or not file.is_file():
            raise HTTPException(404)
        # Built files carry a content hash in their name: cache them.
        cache = "private, max-age=31536000, immutable" if "/assets/" in f"/{rest}" else "no-store"
        return FileResponse(file, headers={**page_headers, "Cache-Control": cache})

    # ---------- data ----------

    @app.get("/ui/api/canvas")
    def canvas(request: Request, board: str = "") -> dict:
        signed_in(request)
        b = current_board(board or None)
        images = on_board(b["id"])
        clusters = db.select("clusters", {"board_id": f"eq.{b['id']}", "order": "created_at.asc",
                                          "select": "*,members:cluster_members(reference_id,score)"})
        return {
            "board": board_json(b),
            "boards": [{"id": x["id"], "name": x["name"], "is_inbox": bool(x["is_inbox"]), "image_count": x["image_count"]}
                       for x in store.boards()],
            "items": items(b["id"], images),
            "references": views(images),
            "clusters": [{**c, "decided_at": None, "updated_at": c["created_at"]} for c in clusters],
            "clustering": any(j["status"] in ("pending", "running") for j in open_jobs("cluster", b["id"])),
        }

    @app.put("/ui/api/canvas/{board_id}")
    async def save_canvas(board_id: str, request: Request) -> dict:
        signed_in(request)
        board_or_404(board_id)
        raw = await request.body()
        if request.headers.get("x-body-encoding") == "gzip":  # big boards arrive gzipped (board-canvas.tsx)
            inflate = zlib.decompressobj(wbits=31)
            try:
                raw = inflate.decompress(raw, MAX_SCENE + 1)
            except zlib.error as err:
                raise HTTPException(400, "Bad body") from err
        if len(raw) > MAX_SCENE:
            raise HTTPException(413, "This board is too large to save")
        try:
            body = json.loads(raw)
        except ValueError as err:
            raise HTTPException(400, "Bad body") from err
        doc, wanted, removed = body.get("document"), body.get("items"), body.get("removed")
        if (not isinstance(doc, dict) or doc.get("type") != "excalidraw" or not isinstance(doc.get("elements"), list)
                or len(doc["elements"]) > MAX_ELEMENTS or not isinstance(wanted, list) or not isinstance(removed, list)):
            raise HTTPException(400, "Bad body")
        known = {r["id"]: r for r in store.query("select id, board_id, on_board from images")}
        before = {i for i, r in known.items() if r["board_id"] == board_id and r["on_board"]}
        rows = []
        for it in wanted:
            try:
                rid = str(it["referenceId"])
                box = [float(it[k]) for k in ("x", "y", "w", "h")] + [float(it.get("z") or 0)]
            except (KeyError, TypeError, ValueError):
                continue
            if rid in known:
                rows.append((rid, *box))
        on_canvas = {r[0] for r in rows}
        gone = [i for i in removed if isinstance(i, str) and i in before and i not in on_canvas]
        added = [r[0] for r in rows if r[0] not in before]
        with store.transaction():
            for rid, x, y, w, h, z in rows:
                store._db.execute("insert into canvas_items (image_id, x, y, w, h, z) values (?, ?, ?, ?, ?, ?) on conflict "
                                  "(image_id) do update set x = excluded.x, y = excluded.y, w = excluded.w, "
                                  "h = excluded.h, z = excluded.z", (rid, x, y, w, h, z))
            for rid in gone:
                store._db.execute("update images set on_board = 0 where id = ?", (rid,))
            store._db.execute("insert into board_canvas (board_id, document, updated_at) values (?, ?, ?) on conflict "
                              "(board_id) do update set document = excluded.document, updated_at = excluded.updated_at",
                              (board_id, json.dumps(doc, separators=(",", ":")), _now()))
        for rid in added:  # dropped from the References sidebar: now on this board
            store.move_image(rid, board_id)
            store.execute("update images set on_board = 1 where id = ?", (rid,))
        return {"ok": True, "added": len(added), "removed": len(gone), "skipped": len(wanted) - len(rows)}

    @app.get("/ui/api/library")
    def library(request: Request, q: str = "", view: str = "") -> dict:
        signed_in(request)
        # view=inbox: saved images on no board's canvas (taken off), as the web app's inbox_references.
        where = " where on_board = 0" if view == "inbox" else ""
        images = store.query(f"select * from images{where} order by created_at desc limit 300")
        words = [w.lower() for w in q.split() if w]
        refs = views(images)
        if words:
            def text(r: dict) -> str:
                a = r.get("analysis") or {}
                return " ".join(str(v) for v in (r.get("title"), r.get("note"), r.get("description"), r.get("page_url"),
                                                 a.get("caption"), " ".join(a.get("tags") or []),
                                                 " ".join(r.get("labels") or []))).lower()
            refs = [r for r in refs if all(w in text(r) for w in words)]
        return {"references": refs}

    @app.get("/ui/api/spec-page")
    def spec_page(request: Request, board: str = "", c: str = "", v: str = "") -> dict:
        """apps/web app/board/spec/page.tsx, on the local store."""
        signed_in(request)
        b = current_board(board or None)
        bid = b["id"]
        all_versions = db.select("design_specs", {"board_id": f"eq.{bid}", "order": "version.desc",
                                                  "select": "id,version,kind,created_at,sources"})
        clusters = [x for x in db.select("clusters", {"board_id": f"eq.{bid}", "order": "created_at.asc",
                                                      "select": "id,name,summary,status,source,members:cluster_members(reference_id)"})
                    if x["status"] != "rejected"]
        images = on_board(bid)

        def scope_of(s: dict) -> str | None:
            return (s.get("sources") or {}).get("cluster_id")

        documented = {scope_of(s) for s in all_versions}
        scope = (next((x for x in clusters if x["id"] == c), None) if c else None) \
            or next((x for x in clusters if x["id"] in documented), None) or (clusters[0] if clusters else None)
        scope_id = scope["id"] if scope else None
        versions = [s for s in all_versions if scope_of(s) == scope_id]
        wanted = int(v) if v.isdigit() else (versions[0]["version"] if versions else None)
        current = next((s for s in versions if s["version"] == wanted), versions[0] if versions else None)
        markdown = ""
        if current:
            row = db.select("design_specs", {"id": f"eq.{current['id']}", "select": "markdown"})
            markdown = (row[0].get("markdown") if row else "") or ""
        refs: dict[str, dict] = {}
        for i in images:
            ref = db._reference(i)
            link = next((u for u in (ref["source_url"], ref["page_url"]) if u and u.startswith(("http://", "https://"))), None)
            cited = {"title": ref["title"] or "Untitled", "url": link, "thumb": f"/ui/img/{i['id']}"}
            hexid = i["id"].replace("-", "")
            for n in range(6, 13):
                refs.setdefault(hexid[:n], cited)
        jobs = open_jobs("spec", bid)
        job = jobs[0] if jobs else None
        job_scope = ((job or {}).get("params") or {}).get("cluster_id")
        job_open = bool(job and job["status"] in ("pending", "running"))
        on = {i["id"] for i in images}
        cluster_list = [{"id": x["id"], "name": x["name"], "status": x["status"], "summary": x.get("summary"),
                         "size": len(x["members"]),
                         "thumbs": [f"/ui/img/{m['reference_id']}" for m in x["members"] if m["reference_id"] in on][:6],
                         "hasDoc": x["id"] in documented} for x in clusters]
        sources = (current or {}).get("sources") or {}
        settings = model_settings()
        _, models = generation.catalog(settings, store.home)
        default_routes = spec.spec_routes(settings)
        return {
            "boardId": bid, "boardName": b["name"],
            "scope": next((x for x in cluster_list if x["id"] == scope_id), None),
            "referenceCount": len(scope["members"]) if scope else len(images),
            "markdown": markdown,
            "version": {"version": current["version"], "kind": current["kind"], "createdAt": current["created_at"],
                        "model": sources.get("model")} if current else None,
            "fallbackReason": sources.get("fallback_reason") if current and current["kind"] == "draft" else None,
            "generationModels": models,
            "defaultModel": default_routes[0].model if default_routes else None,
            "versions": [{"version": s["version"], "kind": s["kind"], "createdAt": s["created_at"]} for s in versions],
            "clusters": cluster_list, "refs": refs,
            "job": {"status": job["status"], "error": job.get("error"), "section": (job.get("params") or {}).get("section"),
                    "model": (job.get("params") or {}).get("spec_model"),
                    "partial": job.get("partial") if job_open else None} if job and job_scope == scope_id else None,
            "busyElsewhere": (next((x["name"] for x in cluster_list if x["id"] == job_scope), "another cluster")
                              if job_scope else "the whole board") if job_open and job_scope != scope_id else None,
            "key": f"{scope_id or 'board'}:{current['id'] if current else 'none'}",
        }

    # ---------- uploads ----------

    @app.post("/ui/api/upload")
    async def upload(request: Request, board: str = "", name: str = "") -> dict:
        signed_in(request)
        b = current_board(board or None)
        data = await request.body()
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "Images up to 50 MB")
        sync = getattr(request.app.state, "sync", None)
        if sync is None:
            raise HTTPException(503, "saving images isn't available")
        title = " ".join(name.split())[:500] or None
        ack = sync.handle({"type": "capture", "id": str(uuid.uuid4()), "image": {"data": base64.b64encode(data).decode()},
                           "page_url": None, "page_title": title, "board_id": b["id"],
                           "captured_at": _now()})
        if ack.get("status") not in ("saved", "duplicate"):
            raise HTTPException(400, ack.get("error") or "Upload failed")
        image = store.image(ack["image_id"])
        if image["board_id"] != b["id"] or not image["on_board"]:  # a duplicate from another board, or taken off
            store.move_image(image["id"], b["id"])
            store.execute("update images set on_board = 1 where id = ?", (image["id"],))
            image = store.image(image["id"])
        return {"ok": True, "reference": views([image])[0]}

    # ---------- the web app's server actions ----------

    def act_rename_board(board_id: str, name: str) -> None:
        board_or_404(board_id)
        clean = " ".join(str(name or "").split())[:120]
        if clean:
            store.rename_board(board_id, clean)

    def act_add_references(board_id: str, ids: list) -> None:
        board_or_404(board_id)
        for rid in image_ids(ids):
            store.move_image(rid, board_id)
            store.execute("update images set on_board = 1 where id = ?", (rid,))
            store.execute("delete from canvas_items where image_id = ?", (rid,))  # a fresh free spot

    def act_remove_from_board(board_id: str, rid: str) -> None:
        store.execute("update images set on_board = 0 where id = ? and board_id = ?", (str(rid), board_id))

    def act_update_reference(rid: str, edit: dict) -> None:
        store.image(str(rid))
        edit = edit if isinstance(edit, dict) else {}

        def text(value: Any, limit: int) -> str | None:
            return (value.strip()[:limit] or None) if isinstance(value, str) else None

        sets: dict[str, Any] = {}
        if "title" in edit:
            sets["user_title"] = text(edit["title"], 500)
        if "note" in edit:
            sets["note"] = text(edit["note"], 5000)
        if "description" in edit:
            sets["description"] = text(edit["description"], 5000)
        if "labels" in edit:
            labels = [x.strip().lower()[:60] for x in (edit["labels"] if isinstance(edit["labels"], list) else [])
                      if isinstance(x, str) and x.strip()]
            sets["labels"] = json.dumps(list(dict.fromkeys(labels))[:30])
        if sets:
            store.execute(f"update images set {', '.join(f'{k} = ?' for k in sets)} where id = ?", (*sets.values(), str(rid)))

    def act_delete_reference(rid: str) -> None:
        store.delete_image(str(rid))

    def act_set_cluster_status(cid: str, status: str) -> None:
        own_cluster(cid)
        if status not in ("accepted", "rejected", "suggested"):
            raise UserError("Unknown status")
        db.update("clusters", {"id": f"eq.{cid}"}, {"status": status})

    def act_rename_cluster(cid: str, name: str) -> None:
        own_cluster(cid)
        clean = str(name or "").strip()[:120]
        if clean:
            db.update("clusters", {"id": f"eq.{cid}"}, {"name": clean})

    def move_specs(from_ids: list[str], to: str | None) -> None:
        for cid in from_ids:
            for row in db.select("design_specs", {"sources->>cluster_id": f"eq.{cid}", "select": "*"}):
                if to is None:
                    db.delete("design_specs", {"id": f"eq.{row['id']}"})
                else:
                    db.update("design_specs", {"id": f"eq.{row['id']}"}, {"sources": {**(row.get("sources") or {}), "cluster_id": to}})

    def act_merge_clusters(ids: list) -> None:
        target, *rest = [str(i) for i in ids] or [""]
        if not rest:
            return
        own_cluster(target)
        rest = [r for r in rest if db.select("clusters", {"id": f"eq.{r}", "select": "id"})]
        members = {m["reference_id"] for m in db.select("cluster_members", {"cluster_id": "in.(" + ",".join(rest) + ")",
                                                                           "select": "reference_id"})} if rest else set()
        db.insert("cluster_members", [{"cluster_id": target, "reference_id": m, "score": 1} for m in members])
        move_specs(rest, target)
        for r in rest:
            db.delete("clusters", {"id": f"eq.{r}"})
        db.update("clusters", {"id": f"eq.{target}"}, {"status": "accepted"})

    def act_add_cluster_members(cid: str, ids: list) -> None:
        own_cluster(cid)
        db.insert("cluster_members", [{"cluster_id": cid, "reference_id": i, "score": 1} for i in image_ids(ids)])

    def act_remove_cluster_member(cid: str, rid: str) -> None:
        own_cluster(cid)
        db.delete("cluster_members", {"cluster_id": f"eq.{cid}", "reference_id": f"eq.{rid}"})

    def act_delete_cluster(cid: str) -> None:
        own_cluster(cid)
        db.delete("clusters", {"id": f"eq.{cid}"})
        move_specs([cid], None)

    def act_create_manual_cluster(board_id: str, name: str, ids: list) -> None:
        board_or_404(board_id)
        clean = str(name or "").strip()[:120] or "New cluster"
        [row] = db.insert("clusters", {"board_id": board_id, "name": clean, "status": "accepted", "source": "user"})
        db.insert("cluster_members", [{"cluster_id": row["id"], "reference_id": i, "score": 1} for i in image_ids(ids)])

    def act_recluster(board_id: str) -> None:
        board_or_404(board_id)
        enqueue("cluster", board_id=board_id)

    def queue_spec(board_id: str, params: dict) -> str:
        status = enqueue("spec", board_id=board_id, params=params)
        if status == "already-queued":
            raise UserError("Another design.md is being written for this board. Try again when it's done.")
        return status

    def generation_params(choice: str | None) -> dict:
        try:
            return generation.params(model_settings(), store.home, choice)
        except chatgpt_plan.PlanError as err:
            raise UserError(str(err)) from err

    def act_generate_spec(board_id: str, cluster_ids: list, cluster_id: str | None = None, fresh: bool = False,
                          choice: str | None = None) -> str:
        board_or_404(board_id)
        if cluster_id:
            own_cluster(cluster_id, board_id)
        focus = [str(i) for i in (cluster_ids if isinstance(cluster_ids, list) else [])][:50]
        result = queue_spec(board_id, {**({"cluster_id": cluster_id} if cluster_id else {"cluster_ids": focus}),
                                       **({"fresh": True} if fresh is True else {}), **generation_params(choice)})
        if cluster_id:  # a cluster with its own design.md is kept by re-clustering
            for c in db.select("clusters", {"id": f"eq.{cluster_id}", "status": "eq.suggested", "select": "id"}):
                db.update("clusters", {"id": f"eq.{c['id']}"}, {"status": "accepted"})
        return result

    def act_regenerate_section(board_id: str, section: str, cluster_id: str | None = None,
                               choice: str | None = None) -> str:
        if section not in SPEC_SECTIONS:
            raise UserError("Unknown section")
        board_or_404(board_id)
        if cluster_id:
            own_cluster(cluster_id, board_id)
        return queue_spec(board_id, {"section": section, **({"cluster_id": cluster_id} if cluster_id else {}),
                                     **generation_params(choice)})

    def act_save_spec_edit(board_id: str, markdown: str, cluster_id: str | None = None) -> int:
        if not isinstance(markdown, str):
            raise UserError("Nothing to save")
        if len(markdown) > 200_000:
            raise UserError("design.md is too long to save (200,000 characters at most)")
        board_or_404(board_id)
        if cluster_id:
            own_cluster(cluster_id, board_id)
        latest = db.select("design_specs", {"board_id": f"eq.{board_id}", "order": "version.desc", "limit": "1",
                                            "select": "version"})
        version = (latest[0]["version"] if latest else 0) + 1
        db.insert("design_specs", {"board_id": board_id, "version": version, "markdown": markdown, "kind": "edit",
                                   "sources": {"cluster_id": cluster_id} if cluster_id else {}})
        return version

    def act_create_board(name: str) -> dict:
        clean = " ".join(str(name or "").split())[:120]
        if not clean:
            raise UserError("Give the board a name")
        b = store.create_board(clean)
        return {"id": b["id"], "name": b["name"]}

    actions: dict[str, Callable[..., Any]] = {
        "renameBoard": act_rename_board, "addReferencesToBoard": act_add_references,
        "removeFromBoard": act_remove_from_board, "updateReference": act_update_reference,
        "deleteReference": act_delete_reference, "setClusterStatus": act_set_cluster_status,
        "renameCluster": act_rename_cluster, "mergeClusters": act_merge_clusters,
        "addClusterMembers": act_add_cluster_members, "removeClusterMember": act_remove_cluster_member,
        "deleteCluster": act_delete_cluster, "createManualCluster": act_create_manual_cluster,
        "reclusterBoard": act_recluster, "generateSpec": act_generate_spec,
        "regenerateSection": act_regenerate_section, "saveSpecEdit": act_save_spec_edit,
        "createBoard": act_create_board,
    }

    @app.post("/ui/api/act/{name}")
    async def act(name: str, request: Request) -> dict:
        signed_in(request)
        fn = actions.get(name)
        if fn is None:
            raise HTTPException(404, "no such action")
        from .ui import _json, _thread

        body = await _json(request) if int(request.headers.get("content-length") or 0) else {}
        args = body.get("args") if isinstance(body.get("args"), list) else []
        try:
            if name in ("generateSpec", "regenerateSection"):
                return {"ok": await _thread(fn, *args)}
            return {"ok": fn(*args)}
        except UserError as err:
            return {"error": str(err)}
        except NotFound as err:
            return {"error": str(err)}
        except TypeError as err:
            raise HTTPException(400, "bad arguments") from err
