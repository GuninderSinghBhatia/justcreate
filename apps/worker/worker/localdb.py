"""The job handlers' database, on the desktop app's local store instead of Supabase.

    db = LocalDB(store)                 # store: worker.store.LocalStore
    Worker(settings, db, queue)         # the same analyze / cluster / spec code as the online worker

It answers the slice of the PostgREST + Storage API that worker/jobs.py and worker/spec.py use, with
the same call shapes (`select(table, {"id": "eq.…", "select": "…"})`, `insert(…, upsert_on=…)`,
`update`, `delete`, `download`, `upload`), so the pipeline has one implementation.

Tables, as the jobs see them:
    boards          boards (+ clustered_at)
    references      images: one reference per saved image (type "image")
    board_items     images.board_id (an image is on exactly one board)
    clusters        clusters, with the embedded relation cluster_members(…)
    cluster_members cluster_images (image_id = reference_id, score)
    analyses, embeddings, design_specs, image_designs   JSON rows in `records`

Everything belongs to one local user, LOCAL_USER: the jobs' user_id filters still apply but always
match. Storage paths are `<LOCAL_USER>/<file>`: library/<sha256>.<ext> for originals, thumbs/<file>
for the thumbnails the analysis writes.

Filters: eq, neq, in.(…), is.null / is.not.null, gt, gte, lt, lte, on a column or a JSON path
(`sources->>job_id`). Select: `*`, columns, `alias:col->key`, and `relation(cols)`. Plus order
(`col.asc|desc`), limit and offset. Data is filtered in Python: a local library is small.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .store import LocalStore

LOCAL_USER = "00000000-0000-4000-8000-000000000000"
THUMBS = "thumbs"
RECORD_TABLES = {"analyses": "reference_id", "embeddings": "reference_id", "image_designs": "reference_id",
                 "design_specs": None}
FILE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
UNIQUE_VIOLATION = "23505"  # the PostgREST code spec.save_version looks for


class LocalDBError(RuntimeError):
    pass


def storage_path(rel: str | None) -> str | None:
    """`library/<file>` or `thumbs/<file>` (as the store keeps them) → the jobs' storage path."""
    return f"{LOCAL_USER}/{Path(rel).name}" if rel else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class LocalDB:
    def __init__(self, store: LocalStore):
        self.store = store
        (store.home / THUMBS).mkdir(parents=True, exist_ok=True)

    def close(self) -> None:
        """The store belongs to the app; nothing to close here."""

    # ---------- reads ----------

    def select(self, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
        params = dict(params)
        columns = params.pop("select", "*")
        order = params.pop("order", None)
        limit = int(params.pop("limit")) if "limit" in params else None
        offset = int(params.pop("offset", 0) or 0)
        rows = [r for r in self._rows(table, params) if all(_matches(r, k, v) for k, v in params.items())]
        if order:
            for part in reversed(order.split(",")):
                col, _, direction = part.partition(".")
                present = [r for r in rows if _get(r, col) is not None]
                missing = [r for r in rows if _get(r, col) is None]
                present.sort(key=lambda r: _sortable(_get(r, col)), reverse=direction.startswith("desc"))
                rows = present + missing  # nulls last, as PostgREST does by default
        rows = rows[offset:offset + limit if limit is not None else None]
        return [self._project(table, r, columns) for r in rows]

    def _rows(self, table: str, params: dict[str, str]) -> list[dict]:
        if table == "boards":
            return [{**b, "user_id": LOCAL_USER} for b in self.store.query("select * from boards")]
        if table in ("references", "board_items"):
            images = self.store.query("select * from images" + _sql_ids("id", params.get("id")),
                                      tuple(_ids(params.get("id")) or ()))
            if table == "references":
                return [self._reference(i) for i in images]
            # Taken off its board's canvas (on_board = 0): still in the library, no longer on the board.
            return [{"board_id": i["board_id"], "reference_id": i["id"], "user_id": LOCAL_USER}
                    for i in images if i.get("on_board", 1)]
        if table == "clusters":
            return [{**c, "user_id": LOCAL_USER} for c in self.store.query("select * from clusters order by created_at")]
        if table == "cluster_members":
            return [{"cluster_id": m["cluster_id"], "reference_id": m["image_id"], "score": m["score"], "user_id": LOCAL_USER}
                    for m in self.store.query("select * from cluster_images")]
        if table in RECORD_TABLES:
            sql, args = "select data from records where tbl = ?", [table]
            key = RECORD_TABLES[table]
            if key and (ids := _ids(params.get(key))) is not None:
                sql += _sql_ids("ref_id", params.get(key))
                args += list(ids)
            elif params.get("board_id", "").startswith("eq."):
                sql += " and board_id = ?"
                args.append(params["board_id"][3:])
            return [json.loads(r["data"]) for r in self.store.query(sql, tuple(args))]
        raise LocalDBError(f"no table {table!r} in the local store")

    def _reference(self, image: dict) -> dict:
        measured = json.loads(image["measured"]) if image.get("measured") else None
        meta = {k: v for k, v in (("measured", measured), ("altText", image.get("alt_text"))) if v}
        original = storage_path(image["path"])
        return {
            "id": image["id"], "user_id": LOCAL_USER, "type": "image",
            "title": image.get("user_title") or image.get("page_title") or image.get("alt_text"),
            "source_url": image.get("source_url"), "page_url": image.get("page_url"),
            "file_path": original, "thumbnail_path": storage_path(image.get("thumbnail")) or original,
            "note": image.get("note"), "labels": json.loads(image["labels"]) if image.get("labels") else [],
            "description": image.get("description"), "metadata": meta, "created_at": image["created_at"],
        }

    def _project(self, table: str, row: dict, columns: str) -> dict:
        out: dict[str, Any] = {}
        for token in _split(columns):
            if token == "*":
                out.update(row)
            elif "(" in token:
                name, inner = token[:-1].split("(", 1)
                alias, _, relation = name.rpartition(":")  # `members:cluster_members(…)`
                out[alias or relation] = self._embedded(table, row, relation, inner)
            else:
                alias, _, expr = token.rpartition(":") if ":" in token else ("", "", token)
                out[alias or _leaf(expr)] = _get(row, expr)
        return out

    def _embedded(self, table: str, row: dict, name: str, columns: str) -> list[dict]:
        if (table, name) != ("clusters", "cluster_members"):
            raise LocalDBError(f"no relation {table}.{name}")
        members = self.store.query("select * from cluster_images where cluster_id = ?", (row["id"],))
        return [self._project("cluster_members", {"cluster_id": m["cluster_id"], "reference_id": m["image_id"],
                                                  "score": m["score"], "user_id": LOCAL_USER}, columns)
                for m in members]

    # ---------- writes ----------

    def insert(self, table: str, rows: list[dict[str, Any]] | dict[str, Any], *, upsert_on: str | None = None,
               ignore_duplicates: bool = False) -> list[dict[str, Any]]:
        many = rows if isinstance(rows, list) else [rows]
        if table == "clusters":
            out = []
            for r in many:
                row = {"id": r.get("id") or str(uuid.uuid4()), "board_id": r["board_id"], "name": r.get("name"),
                       "ai_name": r.get("ai_name"), "summary": r.get("summary"), "source": r.get("source") or "ai",
                       "status": r.get("status") or "suggested", "created_at": r.get("created_at") or _now()}
                self.store.execute(f"insert into clusters ({', '.join(row)}) values ({', '.join(':' + k for k in row)})", row)
                out.append({**row, "user_id": LOCAL_USER})
            return out
        if table == "cluster_members":
            self._members(many)
            return many
        if table in RECORD_TABLES:
            return [self._put_record(table, r, upsert_on, ignore_duplicates) for r in many]
        raise LocalDBError(f"can't insert into {table!r} in the local store")

    def _members(self, many: list[dict]) -> None:
        with self.store.transaction():
            for m in many:
                self.store._db.execute(
                    "insert into cluster_images (cluster_id, image_id, score) values (?, ?, ?) "
                    "on conflict (cluster_id, image_id) do update set score = excluded.score",
                    (m["cluster_id"], m["reference_id"], float(m.get("score", 1))))

    def _put_record(self, table: str, row: dict, upsert_on: str | None, ignore_duplicates: bool) -> dict:
        key = RECORD_TABLES[table]
        row = {**row, "user_id": row.get("user_id") or LOCAL_USER}
        rid = str(row[key]) if key else str(row.get("id") or uuid.uuid4())
        if not key:
            row["id"] = rid
        with self.store.transaction():
            db = self.store._db
            found = db.execute("select data from records where tbl = ? and id = ?", (table, rid)).fetchone()
            if found:
                if not upsert_on:
                    raise LocalDBError(f"{table}: duplicate key ({UNIQUE_VIOLATION})")
                if ignore_duplicates:
                    return json.loads(found["data"])
                row = {**json.loads(found["data"]), **row}
            else:
                row.setdefault("created_at", _now())
            if table == "design_specs":
                taken = db.execute("select data from records where tbl = 'design_specs' and board_id = ?",
                                   (row["board_id"],)).fetchall()
                if any(json.loads(t["data"]).get("version") == row.get("version") and json.loads(t["data"])["id"] != rid
                       for t in taken):
                    raise LocalDBError(f"design_specs: version {row.get('version')} exists ({UNIQUE_VIOLATION})")
            db.execute("insert into records (tbl, id, board_id, ref_id, data, created_at) values (?, ?, ?, ?, ?, ?) "
                       "on conflict (tbl, id) do update set data = excluded.data, board_id = excluded.board_id, "
                       "ref_id = excluded.ref_id",
                       (table, rid, row.get("board_id"), row.get("reference_id"), _dump(row), row["created_at"]))
        return row

    def update(self, table: str, match: dict[str, str], values: dict[str, Any]) -> None:
        if table == "boards":
            allowed = {"clustered_at": "clustered_at", "name": "name"}
            self._update_sql("boards", match, values, allowed)
        elif table == "references":
            if set(values) - {"thumbnail_path"}:
                raise LocalDBError(f"references: can't update {sorted(values)} locally")
            path = values["thumbnail_path"]
            name = path.split("/", 1)[1] if path and path.startswith(LOCAL_USER + "/") else None
            if not name or not FILE_NAME.match(name):
                raise LocalDBError("not a local storage path")
            for row in self.select("references", {**match, "select": "id"}):
                self.store.execute("update images set thumbnail = ? where id = ?", (f"{THUMBS}/{name}", row["id"]))
        elif table == "clusters":
            self._update_sql("clusters", match, values, {k: k for k in ("name", "ai_name", "summary", "status", "source")})
        elif table in RECORD_TABLES:
            for row in self.select(table, {**match, "select": "*"}):
                key = RECORD_TABLES[table]
                self._put_record(table, {**row, **values, **({key: row[key]} if key else {})}, "id", False)
        else:
            raise LocalDBError(f"can't update {table!r} in the local store")

    def _update_sql(self, table: str, match: dict, values: dict, allowed: dict[str, str]) -> None:
        unknown = set(values) - set(allowed)
        if unknown:
            raise LocalDBError(f"{table}: can't update {sorted(unknown)} locally")
        ids = [r["id"] for r in self.select(table, {**match, "select": "id"})]
        if not ids or not values:
            return
        sets = ", ".join(f"{allowed[k]} = ?" for k in values)
        with self.store.transaction():
            for i in ids:
                self.store._db.execute(f"update {table} set {sets} where id = ?", (*values.values(), i))

    def delete(self, table: str, match: dict[str, str]) -> None:
        if table == "clusters":
            ids = [r["id"] for r in self.select("clusters", {**match, "select": "id"})]
            with self.store.transaction():
                for i in ids:
                    self.store._db.execute("delete from clusters where id = ?", (i,))  # members cascade
        elif table == "cluster_members":
            for m in self.select("cluster_members", {**match, "select": "cluster_id,reference_id"}):
                self.store.execute("delete from cluster_images where cluster_id = ? and image_id = ?",
                                   (m["cluster_id"], m["reference_id"]))
        elif table in RECORD_TABLES:
            key = RECORD_TABLES[table]
            for row in self.select(table, {**match, "select": "*"}):
                self.store.execute("delete from records where tbl = ? and id = ?", (table, str(row[key] if key else row["id"])))
        else:
            raise LocalDBError(f"can't delete from {table!r} in the local store")

    def rpc(self, fn: str, args: dict[str, Any]) -> Any:
        raise LocalDBError(f"no function {fn!r} locally (the desktop app uses the SQLite job queue)")

    # ---------- files ----------

    def _file(self, path: str) -> Path:
        user, _, name = (path or "").partition("/")
        if user != LOCAL_USER or not FILE_NAME.match(name) or name.startswith("."):
            raise LocalDBError("Not a storage path")
        return self.store.home / (THUMBS if name.startswith("thumb-") else self.store.library.name) / name

    def download(self, path: str) -> bytes:
        file = self._file(path)
        if not file.exists():
            raise LocalDBError("file not found")
        return file.read_bytes()

    def upload(self, path: str, data: bytes, content_type: str) -> None:
        file = self._file(path)
        if file.parent.name != THUMBS:
            raise LocalDBError("only thumbnails are written through the jobs")
        fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".incoming-")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            os.replace(tmp, file)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


# ---------- PostgREST-style filters ----------

def _split(columns: str) -> list[str]:
    """Top-level comma split: `id,cluster_members(reference_id,score)` → 2 tokens."""
    out, depth, cur = [], 0, ""
    for ch in columns:
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
            continue
        depth += ch == "("
        depth -= ch == ")"
        cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def _leaf(expr: str) -> str:
    return re.split(r"->>?", expr)[-1]


def _get(row: dict, expr: str) -> Any:
    """`col`, `col->key` (JSON) or `col->>key` (text)."""
    parts = re.split(r"(->>?)", expr)
    value: Any = row.get(parts[0])
    text = False
    for i in range(1, len(parts), 2):
        if isinstance(value, str) and value[:1] in "{[":
            try:
                value = json.loads(value)
            except ValueError:
                return None
        value = value.get(parts[i + 1]) if isinstance(value, dict) else None
        text = parts[i] == "->>"
    if text and value is not None and not isinstance(value, str):
        return json.dumps(value) if isinstance(value, (dict, list)) else _text(value)
    return value


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _sortable(value: Any):
    return (0, value) if isinstance(value, (int, float)) and not isinstance(value, bool) else (1, _text(value))


def _ids(cond: str | None) -> list[str] | None:
    if not cond:
        return None
    if cond.startswith("eq."):
        return [cond[3:]]
    if cond.startswith("in.(") and cond.endswith(")"):
        return [v for v in cond[4:-1].split(",") if v]
    return None


def _sql_ids(column: str, cond: str | None) -> str:
    ids = _ids(cond)
    if ids is None:
        return ""
    if not ids:
        return " and 0" if column == "ref_id" else " where 0"
    marks = ",".join("?" * len(ids))
    return f" and {column} in ({marks})" if column == "ref_id" else f" where {column} in ({marks})"


def _matches(row: dict, key: str, cond: str) -> bool:
    value = _get(row, key)
    op, _, arg = cond.partition(".")
    if op == "is":
        return (value is None) if arg == "null" else (value is not None) if arg == "not.null" else _text(value) == arg
    if value is None:
        return False  # SQL: comparisons with null are never true
    if op == "eq":
        return _text(value) == arg
    if op == "neq":
        return _text(value) != arg
    if op == "in":
        return _text(value) in (arg[1:-1].split(",") if len(arg) > 2 else [])
    if op in ("gt", "gte", "lt", "lte"):
        left, right = _sortable(value), _sortable(_number(arg) if isinstance(value, (int, float)) else arg)
        return {"gt": left > right, "gte": left >= right, "lt": left < right, "lte": left <= right}[op]
    raise LocalDBError(f"filter {op!r} isn't supported locally")


def _number(text: str) -> float | str:
    try:
        return float(text)
    except ValueError:
        return text


def _dump(row: dict) -> str:
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False, default=str)
