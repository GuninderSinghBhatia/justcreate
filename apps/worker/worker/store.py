"""Local storage for the desktop app: one SQLite file plus the image files beside it.

    store = LocalStore(settings.local_home)      # ~/JustCreate by default (JUSTCREATE_HOME)
    image, created = store.add_image(data, mime, board_id=None, page_url=...)
    store.export_board(board_id, "~/Desktop/moodboard.zip")

Layout of the home folder:
    justcreate.db          boards, images, clusters, cluster_images, usage (this module)
    library/<sha256>.<ext> one file per distinct image; rows store this path, relative to home
    jobs.db, llm_cache.db  the job queue (queue.SqliteQueue) and LLM cache (cache.Store): separate
                           files, each with its own schema version

Schema changes are numbered MIGRATIONS, applied in order; `pragma user_version` records the last
one applied, so an older file is upgraded in place on open.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LIBRARY = "library"
DB_NAME = "justcreate.db"
INBOX = "Inbox"

MIGRATIONS: list[str] = [
    # 1: boards, images, clusters, usage
    """
    create table boards (
      id         text primary key,
      name       text not null,
      is_inbox   integer not null default 0,
      created_at text not null,
      updated_at text not null
    );
    create unique index boards_one_inbox on boards (is_inbox) where is_inbox = 1;

    create table images (
      id          text primary key,
      sha256      text not null unique,
      path        text not null,
      mime        text not null,
      bytes       integer not null,
      width       integer,
      height      integer,
      board_id    text not null references boards (id) on delete cascade,
      sort_order  real not null default 0,
      source_url  text,
      page_url    text,
      page_title  text,
      alt_text    text,
      captured_at text,
      created_at  text not null
    );
    create index images_board_idx on images (board_id, sort_order, created_at);

    create table clusters (
      id         text primary key,
      board_id   text not null references boards (id) on delete cascade,
      name       text,
      source     text not null default 'ai' check (source in ('ai', 'user')),
      status     text not null default 'suggested' check (status in ('suggested', 'accepted')),
      created_at text not null
    );
    create index clusters_board_idx on clusters (board_id);

    create table cluster_images (
      cluster_id text not null references clusters (id) on delete cascade,
      image_id   text not null references images (id) on delete cascade,
      primary key (cluster_id, image_id)
    );

    create table usage (
      day           text not null,
      provider      text not null,
      model         text not null,
      task          text not null,
      requests      integer not null default 0,
      input_tokens  integer not null default 0,
      output_tokens integer not null default 0,
      primary key (day, provider, model, task)
    );
    """,
    # 2: what measure() knows about an image (worker/measure.py), as JSON: the page's DOM values
    #    sent with the capture, later the pixel measurements
    """
    alter table images add column measured text
    """,
    # 3: the AI pipeline runs on local images (worker/localdb.py): card thumbnails, when a board was
    #    last clustered, clusters with a summary and a rejected state, member scores, and `records`
    #    for what the jobs write (analyses, embeddings, design.md versions, per-image DESIGN.md).
    #    clusters / cluster_images are rebuilt (SQLite can't change a check constraint): new tables,
    #    rows copied, old ones dropped, new ones renamed (references follow the rename).
    """
    alter table images add column thumbnail text;
    alter table boards add column clustered_at text;
    create table clusters_v3 (
      id         text primary key,
      board_id   text not null references boards (id) on delete cascade,
      name       text,
      ai_name    text,
      summary    text,
      source     text not null default 'ai' check (source in ('ai', 'user')),
      status     text not null default 'suggested' check (status in ('suggested', 'accepted', 'rejected')),
      created_at text not null
    );
    create table cluster_images_v3 (
      cluster_id text not null references clusters_v3 (id) on delete cascade,
      image_id   text not null references images (id) on delete cascade,
      score      real not null default 1,
      primary key (cluster_id, image_id)
    );
    insert into clusters_v3 (id, board_id, name, ai_name, source, status, created_at)
      select id, board_id, name, name, source, status, created_at from clusters;
    insert into cluster_images_v3 (cluster_id, image_id) select cluster_id, image_id from cluster_images;
    drop table cluster_images;
    drop table clusters;
    alter table clusters_v3 rename to clusters;
    alter table cluster_images_v3 rename to cluster_images;
    create index clusters_board_idx on clusters (board_id);
    create table records (
      tbl        text not null,
      id         text not null,
      board_id   text,
      ref_id     text,
      data       text not null,
      created_at text not null,
      primary key (tbl, id)
    );
    create index records_board_idx on records (tbl, board_id);
    create index records_ref_idx on records (tbl, ref_id)
    """,
    # 4: the canvas board (worker/ui_canvas.py, the web app's board): what the user writes on a
    #    reference (title, note, labels as a JSON list, description), on_board = 0 for an image taken
    #    off its board's canvas (kept in the library, as the web app's board_items), each image's place
    #    on the canvas, and each board's Excalidraw scene.
    """
    alter table images add column user_title text;
    alter table images add column note text;
    alter table images add column labels text;
    alter table images add column description text;
    alter table images add column on_board integer not null default 1;
    create table canvas_items (
      image_id text primary key references images (id) on delete cascade,
      x real not null, y real not null, w real not null, h real not null, z real not null default 0
    );
    create table board_canvas (
      board_id   text primary key references boards (id) on delete cascade,
      document   text not null,
      updated_at text not null
    );
    """,
]
SCHEMA_VERSION = len(MIGRATIONS)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class NotFound(LookupError):
    pass


class LocalStore:
    """Thread-safe (one connection behind a lock). Another process on the same file is safe too:
    WAL mode, and writes are single statements or explicit transactions."""

    def __init__(self, home: str | Path, clock=_now):
        self.home = Path(home).expanduser()
        self.library = self.home / LIBRARY
        self.library.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._db = sqlite3.connect(self.home / DB_NAME, check_same_thread=False, isolation_level=None, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("pragma journal_mode=wal")
        self._db.execute("pragma busy_timeout=30000")
        self._db.execute("pragma foreign_keys=on")
        self.migrate()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---------- migrations ----------

    def migrate(self) -> int:
        """Applies the migrations this file hasn't had yet, each in its own transaction. Returns the
        version now in place. A file from a newer app is left alone (and refused)."""
        with self._lock:
            version = self._db.execute("pragma user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(f"{self.home / DB_NAME} is schema v{version}; this app knows up to v{SCHEMA_VERSION}")
            for number in range(version + 1, SCHEMA_VERSION + 1):
                self._db.execute("begin immediate")
                try:
                    for statement in _statements(MIGRATIONS[number - 1]):
                        self._db.execute(statement)
                    self._db.execute(f"pragma user_version={number}")
                    self._db.execute("commit")
                except BaseException:
                    self._db.execute("rollback")
                    raise
            return SCHEMA_VERSION

    # ---------- raw access (worker/localdb.py) ----------

    def query(self, sql: str, args: tuple | dict = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def execute(self, sql: str, args: tuple | dict = ()) -> int:
        """Runs one write; returns the rows changed."""
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def transaction(self):
        """`with store.transaction():` several writes as one (BEGIN IMMEDIATE … COMMIT / ROLLBACK)."""
        store = self

        class _Tx:
            def __enter__(self):
                store._lock.acquire()
                store._db.execute("begin immediate")

            def __exit__(self, kind, *_):
                try:
                    store._db.execute("rollback" if kind else "commit")
                finally:
                    store._lock.release()
                return False

        return _Tx()

    @property
    def version(self) -> int:
        with self._lock:
            return self._db.execute("pragma user_version").fetchone()[0]

    # ---------- boards ----------

    def create_board(self, name: str) -> dict:
        now = self.clock()
        row = {"id": str(uuid.uuid4()), "name": name.strip() or "Untitled", "is_inbox": 0, "created_at": now, "updated_at": now}
        with self._lock:
            self._db.execute("insert into boards (id, name, is_inbox, created_at, updated_at) values "
                             "(:id, :name, :is_inbox, :created_at, :updated_at)", row)
        return row

    def inbox(self) -> dict:
        """The board captures land on when they name none; created on first use."""
        with self._lock:
            row = self._db.execute("select * from boards where is_inbox = 1").fetchone()
            if row:
                return dict(row)
            now = self.clock()
            self._db.execute("insert or ignore into boards (id, name, is_inbox, created_at, updated_at) values (?, ?, 1, ?, ?)",
                             (str(uuid.uuid4()), INBOX, now, now))
            return dict(self._db.execute("select * from boards where is_inbox = 1").fetchone())

    def board(self, board_id: str) -> dict:
        with self._lock:
            row = self._db.execute("select * from boards where id = ?", (board_id,)).fetchone()
        if row is None:
            raise NotFound(f"no board {board_id}")
        return dict(row)

    def find_board(self, id_or_name: str) -> dict:
        """By id, else by name (case ignored); for the CLI."""
        with self._lock:
            row = self._db.execute("select * from boards where id = ? or lower(name) = lower(?) order by created_at limit 1",
                                   (id_or_name, id_or_name)).fetchone()
        if row is None:
            raise NotFound(f"no board {id_or_name!r}")
        return dict(row)

    def boards(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "select b.*, count(i.id) as image_count from boards b left join images i on i.board_id = b.id "
                "group by b.id order by b.is_inbox desc, b.created_at").fetchall()
        return [dict(r) for r in rows]

    def rename_board(self, board_id: str, name: str) -> None:
        with self._lock:
            if not self._db.execute("update boards set name = ?, updated_at = ? where id = ?",
                                    (name.strip() or "Untitled", self.clock(), board_id)).rowcount:
                raise NotFound(f"no board {board_id}")

    # ---------- images ----------

    def image_by_hash(self, sha256: str) -> dict | None:
        with self._lock:
            row = self._db.execute("select * from images where sha256 = ?", (sha256,)).fetchone()
        return dict(row) if row else None

    def image(self, image_id: str) -> dict:
        with self._lock:
            row = self._db.execute("select * from images where id = ?", (image_id,)).fetchone()
        if row is None:
            raise NotFound(f"no image {image_id}")
        return dict(row)

    def images(self, board_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("select * from images where board_id = ? order by sort_order, created_at",
                                    (board_id,)).fetchall()
        return [dict(r) for r in rows]

    def file_path(self, image: dict) -> Path:
        return self.home / image["path"]

    def add_image(self, data: bytes, sha256: str, ext: str, mime: str, *, board_id: str | None = None,
                  width: int | None = None, height: int | None = None, **meta: Any) -> tuple[dict, bool]:
        """Stores `data` (already validated, `sha256` its digest) once. Returns (image, created):
        created is False when an image with the same bytes was already stored (that row comes back,
        unchanged). Safe to call twice at once with the same bytes: one row wins."""
        existing = self.image_by_hash(sha256)
        if existing:
            return existing, False
        board_id = board_id or self.inbox()["id"]
        self.board(board_id)  # NotFound before anything is written
        rel = f"{LIBRARY}/{sha256}.{ext}"
        self._write_file(self.home / rel, data)
        now = self.clock()
        row = {"id": str(uuid.uuid4()), "sha256": sha256, "path": rel, "mime": mime, "bytes": len(data),
               "width": width, "height": height, "board_id": board_id, "created_at": now,
               **{k: meta.get(k) for k in ("source_url", "page_url", "page_title", "alt_text", "captured_at")},
               "measured": json.dumps(meta["measured"], separators=(",", ":"), ensure_ascii=False) if meta.get("measured") else None}
        with self._lock:
            try:
                row["sort_order"] = self._db.execute(
                    "select coalesce(max(sort_order), 0) + 1 from images where board_id = ?", (board_id,)).fetchone()[0]
                self._db.execute(f"insert into images ({', '.join(row)}) values ({', '.join(':' + k for k in row)})", row)
            except sqlite3.IntegrityError as err:
                if "sha256" not in str(err):
                    raise
                return self.image_by_hash(sha256), False  # the same bytes arrived twice at once
        return row, True

    def _write_file(self, path: Path, data: bytes) -> None:
        """Atomic: a crash leaves either no file or the whole file, never half of one. A file
        already there has the same bytes (its name is their hash), so it is kept."""
        with self._write_lock:  # the same image twice at once: the second finds the first's file
            if path.exists() and path.stat().st_size == len(data):
                return
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".incoming-")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except PermissionError:
                # Windows: another process is replacing the same file right now. Same name, same bytes.
                Path(tmp).unlink(missing_ok=True)
                if not (path.exists() and path.stat().st_size == len(data)):
                    raise
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise

    def move_image(self, image_id: str, board_id: str, sort_order: float | None = None) -> None:
        self.board(board_id)
        with self._lock:
            if sort_order is None:
                sort_order = self._db.execute(
                    "select coalesce(max(sort_order), 0) + 1 from images where board_id = ?", (board_id,)).fetchone()[0]
            if not self._db.execute("update images set board_id = ?, sort_order = ? where id = ?",
                                    (board_id, sort_order, image_id)).rowcount:
                raise NotFound(f"no image {image_id}")
            # A cluster belongs to one board: an image leaving the board leaves its clusters.
            self._db.execute("delete from cluster_images where image_id = ? and cluster_id in "
                             "(select id from clusters where board_id != ?)", (image_id, board_id))

    def delete_image(self, image_id: str) -> None:
        """Removes the image's row and what the jobs wrote about it; the file goes too unless
        another row still points at it (never, while sha256 is unique)."""
        image = self.image(image_id)
        with self.transaction():
            self._db.execute("delete from records where ref_id = ?", (image_id,))
            self._db.execute("delete from images where id = ?", (image_id,))
        for rel in (image["path"], image.get("thumbnail")):
            if rel and not self.query("select 1 from images where path = ? or thumbnail = ?", (rel, rel)):
                (self.home / rel).unlink(missing_ok=True)

    def delete_board(self, board_id: str, move_to: str | None = None) -> None:
        """Deletes a board (not the Inbox). Its images move to `move_to`, else to the Inbox."""
        board = self.board(board_id)
        if board["is_inbox"]:
            raise ValueError("the Inbox can't be deleted")
        target = move_to or self.inbox()["id"]
        for image in self.images(board_id):
            self.move_image(image["id"], target)
        with self.transaction():
            self._db.execute("delete from records where board_id = ?", (board_id,))
            self._db.execute("delete from boards where id = ?", (board_id,))

    # ---------- clusters ----------

    def replace_suggested_clusters(self, board_id: str, groups: list[dict]) -> list[dict]:
        """Swaps the board's suggested AI clusters for `groups` ({name, image_ids}); accepted and
        user-made clusters stay. Image ids from other boards are dropped."""
        self.board(board_id)
        on_board = {i["id"] for i in self.images(board_id)}
        out = []
        with self._lock:
            self._db.execute("begin immediate")
            try:
                self._db.execute("delete from clusters where board_id = ? and source = 'ai' and status = 'suggested'", (board_id,))
                for group in groups:
                    cluster = {"id": str(uuid.uuid4()), "board_id": board_id, "name": group.get("name"),
                               "source": "ai", "status": "suggested", "created_at": self.clock()}
                    self._db.execute("insert into clusters (id, board_id, name, source, status, created_at) values "
                                     "(:id, :board_id, :name, :source, :status, :created_at)", cluster)
                    members = [i for i in dict.fromkeys(group.get("image_ids", [])) if i in on_board]
                    self._db.executemany("insert into cluster_images (cluster_id, image_id) values (?, ?)",
                                         [(cluster["id"], i) for i in members])
                    out.append({**cluster, "image_ids": members})
                self._db.execute("commit")
            except BaseException:
                self._db.execute("rollback")
                raise
        return out

    def clusters(self, board_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("select * from clusters where board_id = ? order by created_at", (board_id,)).fetchall()
            members = self._db.execute(
                "select ci.cluster_id, ci.image_id from cluster_images ci join clusters c on c.id = ci.cluster_id "
                "where c.board_id = ?", (board_id,)).fetchall()
        by_cluster: dict[str, list[str]] = {}
        for m in members:
            by_cluster.setdefault(m["cluster_id"], []).append(m["image_id"])
        return [{**dict(r), "image_ids": by_cluster.get(r["id"], [])} for r in rows]

    # ---------- usage ----------

    def record_usage(self, provider: str, model: str, task: str, input_tokens: int = 0, output_tokens: int = 0,
                     requests: int = 1, day: str | None = None) -> None:
        """Adds one LLM call (or several) to the day's totals for that provider / model / task."""
        with self._lock:
            self._db.execute(
                "insert into usage (day, provider, model, task, requests, input_tokens, output_tokens) values (?, ?, ?, ?, ?, ?, ?) "
                "on conflict (day, provider, model, task) do update set requests = requests + excluded.requests, "
                "input_tokens = input_tokens + excluded.input_tokens, output_tokens = output_tokens + excluded.output_tokens",
                (day or self.clock()[:10], provider, model, task, requests, input_tokens, output_tokens))

    def usage(self, since: str | None = None) -> list[dict]:
        with self._lock:
            rows = self._db.execute("select * from usage where day >= ? order by day, provider, model, task",
                                    (since or "",)).fetchall()
        return [dict(r) for r in rows]

    # ---------- export ----------

    def export_board(self, board_id: str, dest: str | Path, as_zip: bool | None = None) -> Path:
        """Writes the board as a folder (or a .zip: when `dest` ends in .zip, or as_zip) holding
        board.json (the board, its images' metadata, its clusters) and images/<file>. Returns the
        path written. Refuses to write into a folder that already has files in it."""
        board = self.board(board_id)
        images = self.images(board_id)
        dest = Path(dest).expanduser()
        as_zip = dest.suffix.lower() == ".zip" if as_zip is None else as_zip
        if as_zip and dest.suffix.lower() != ".zip":
            dest = dest.with_name(dest.name + ".zip")
        names = {i["id"]: f"images/{Path(i['path']).name}" for i in images}
        manifest = {
            "format": "justcreate-board", "version": 1, "exported_at": self.clock(),
            "board": {k: board[k] for k in ("id", "name", "created_at", "updated_at")},
            "images": [{**{k: i[k] for k in ("id", "sha256", "mime", "bytes", "width", "height", "sort_order", "source_url",
                                              "page_url", "page_title", "alt_text", "captured_at", "created_at")},
                        "measured": json.loads(i["measured"]) if i.get("measured") else None,
                        "file": names[i["id"]]} for i in images],
            "clusters": [{k: c[k] for k in ("id", "name", "source", "status", "image_ids")} for c in self.clusters(board_id)],
        }
        body = json.dumps(manifest, indent=2, ensure_ascii=False)
        if as_zip:
            if dest.exists():
                raise FileExistsError(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            with zipfile.ZipFile(tmp, "w") as z:
                z.writestr("board.json", body, compress_type=zipfile.ZIP_DEFLATED)
                for i in images:  # images are already compressed: stored as they are
                    z.write(self.file_path(i), names[i["id"]], compress_type=zipfile.ZIP_STORED)
            os.replace(tmp, dest)
            return dest
        if dest.exists() and any(dest.iterdir()):
            raise FileExistsError(dest)
        (dest / "images").mkdir(parents=True, exist_ok=True)
        for i in images:
            shutil.copyfile(self.file_path(i), dest / names[i["id"]])
        (dest / "board.json").write_text(body, encoding="utf-8")
        return dest


def _statements(script: str) -> list[str]:
    """A migration split into statements (none of ours has a ';' inside a literal), so each runs
    inside the migration's transaction: executescript() would commit first."""
    return [s.strip() for s in script.split(";") if s.strip()]
