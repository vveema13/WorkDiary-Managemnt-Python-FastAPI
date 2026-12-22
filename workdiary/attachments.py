"""Files attached to tasks, updates and confirmations.

Files live on disk under DATA_DIR/attachments/<task_id>/<random>_<safe-name>; the DB only stores metadata.
Paths are always rebuilt from the DB row (never from user input), and checked to stay inside that folder.
"""
from __future__ import annotations

import mimetypes
import re
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import BinaryIO

from . import config
from .db import mine
from .tasks import _require, now_str, rows

MAX_BYTES = 25 * 1024 * 1024          # per file
_CHUNK = 1024 * 1024
# Shown in the browser; everything else is downloaded (an uploaded .html/.svg must never run as a page).
INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf", "text/plain"}


def root() -> Path:
    return config.DATA_DIR / "attachments"


def _safe_name(name: str) -> str:
    name = Path(name.replace("\\", "/")).name.strip() or "file"
    name = re.sub(r"[^\w.\- ()]+", "_", name)[:120].strip(" .") or "file"
    return name


def path_of(a: dict) -> Path:
    base = root().resolve()
    p = (base / str(a["task_id"]) / a["stored_name"]).resolve()
    if base not in p.parents:
        raise ValueError("Bad attachment path")
    return p


def save(c: sqlite3.Connection, task_id: int, filename: str, data: BinaryIO, *,
         update_id: int | None = None, confirmation_id: int | None = None) -> int:
    """Stream one upload to disk (≤ MAX_BYTES) and record it. Raises ValueError if too big/empty."""
    _require(c, task_id)
    if update_id is not None:
        r = c.execute("SELECT task_id FROM task_updates WHERE id = ?", (update_id,)).fetchone()
        if not r or r["task_id"] != task_id:
            raise ValueError("That update doesn't belong to this task")
    if confirmation_id is not None:
        r = c.execute("SELECT task_id FROM confirmations WHERE id = ?", (confirmation_id,)).fetchone()
        if not r or r["task_id"] != task_id:
            raise ValueError("That confirmation doesn't belong to this task")
    display = _safe_name(filename)
    stored = f"{uuid.uuid4().hex[:12]}_{display}"
    folder = root() / str(task_id)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / stored
    size = 0
    try:
        with open(dest, "wb") as out:
            while chunk := data.read(_CHUNK):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError(f"“{display}” is larger than {MAX_BYTES // (1024 * 1024)} MB")
                out.write(chunk)
        if size == 0:
            raise ValueError(f"“{display}” is empty")
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    mime = mimetypes.guess_type(display)[0] or "application/octet-stream"
    cur = c.execute(
        "INSERT INTO attachments(task_id, update_id, confirmation_id, filename, stored_name, size, mime, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)", (task_id, update_id, confirmation_id, display, stored, size, mime, now_str()))
    return cur.lastrowid


def save_many(c: sqlite3.Connection, task_id: int, files: list[tuple[str, BinaryIO]], **link) -> list[int]:
    """All or nothing: if one file fails, the ones already written in this call are removed again."""
    ids: list[int] = []
    try:
        for name, data in files:
            ids.append(save(c, task_id, name, data, **link))
    except BaseException:
        for a in rows(c, f"SELECT * FROM attachments WHERE id IN ({','.join('?' * len(ids))})", ids) if ids else []:
            path_of(a).unlink(missing_ok=True)
        raise
    return ids


def get(c: sqlite3.Connection, aid: int) -> dict:
    r = c.execute(f"SELECT * FROM attachments WHERE id = ? AND task_id IN (SELECT id FROM tasks WHERE {mine(c)})", (aid,)).fetchone()
    if not r:
        raise LookupError(f"Attachment {aid} not found")
    return dict(r)


def delete(c: sqlite3.Connection, aid: int) -> int:
    a = get(c, aid)
    c.execute("DELETE FROM attachments WHERE id = ?", (aid,))
    path_of(a).unlink(missing_ok=True)
    return a["task_id"]


def delete_task_files(task_id: int) -> None:
    """Called after a task is deleted (its rows go by ON DELETE CASCADE)."""
    folder = root() / str(int(task_id))
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)


# Every file with where it came from: source = 'task' | 'update' | 'confirmation', plus that item's text.
_LISTING = """
SELECT a.*, t.title AS task_title, t.status AS task_status,
       CASE WHEN a.confirmation_id IS NOT NULL THEN 'confirmation'
            WHEN a.update_id IS NOT NULL THEN 'update' ELSE 'task' END AS source,
       COALESCE(cf.what, u.text, '') AS source_text, cf.status AS source_status
FROM attachments a
JOIN tasks t ON t.id = a.task_id
LEFT JOIN task_updates u ON u.id = a.update_id
LEFT JOIN confirmations cf ON cf.id = a.confirmation_id
"""


def for_task(c: sqlite3.Connection, task_id: int) -> list[dict]:
    """A task's files, newest first, with their source."""
    return rows(c, _LISTING + f"WHERE {mine(c, 't')} AND a.task_id = ? ORDER BY a.id DESC", (task_id,))


def library(c: sqlite3.Connection, q: str = "", kind: str = "") -> list[dict]:
    """All files across tasks (newest first), optionally filtered by file name / task title and file kind."""
    where, args = [mine(c, "t")], []
    if q.strip():
        where.append("(a.filename LIKE ? OR t.title LIKE ? OR COALESCE(cf.what, u.text, '') LIKE ?)")
        args += [f"%{q.strip()}%"] * 3
    exts = KINDS.get(kind)
    if exts:
        where.append("(" + " OR ".join("lower(a.filename) LIKE ?" for _ in exts) + ")")
        args += [f"%.{e}" for e in exts]
    sql = _LISTING + " WHERE " + " AND ".join(where) + " ORDER BY a.id DESC"
    return rows(c, sql, args)


KINDS = {
    "pdf": ["pdf"],
    "image": ["png", "jpg", "jpeg", "gif", "webp", "heic", "svg"],
    "office": ["doc", "docx", "xls", "xlsx", "csv", "ppt", "pptx"],
    "mail": ["eml", "msg"],
    "text": ["txt", "md", "log", "json"],
}


def kind_of(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return next((k for k, exts in KINDS.items() if ext in exts), "other")


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} MB"


def attach_files(c: sqlite3.Connection, tasks_: list[dict], confirmations: list[dict] | None = None) -> None:
    """Decorate already-loaded dicts (one query):
       task      → t['files'] (all of the task's files) · t['file_count']
       update    → u['files'] for every dict in t['updates' / 'recent_updates' / 'older_updates']
       confirm   → cf['files'] for every dict in t['confirms'] and in `confirmations` (open_confirmations rows)"""
    confirmations = confirmations or []
    task_ids = {t["id"] for t in tasks_} | {x["task_id"] for x in confirmations}
    by_task: dict[int, list[dict]] = {}
    if task_ids:
        ids = list(task_ids)
        for a in rows(c, _LISTING + f"WHERE a.task_id IN ({','.join('?' * len(ids))}) ORDER BY a.id", ids):
            by_task.setdefault(a["task_id"], []).append(a)
    for t in tasks_:
        files = by_task.get(t["id"], [])
        t["files"] = files
        t["file_count"] = len(files)
        by_update: dict[int, list[dict]] = {}
        by_conf: dict[int, list[dict]] = {}
        for a in files:
            if a["update_id"]:
                by_update.setdefault(a["update_id"], []).append(a)
            if a["confirmation_id"]:
                by_conf.setdefault(a["confirmation_id"], []).append(a)
        for key in ("updates", "pinned_updates", "recent_updates", "older_updates"):
            for u in t.get(key) or []:
                u["files"] = by_update.get(u["id"], [])
        for cf in t.get("confirms") or []:
            cf["files"] = by_conf.get(cf["id"], [])
    for x in confirmations:
        x["files"] = [a for a in by_task.get(x["task_id"], []) if a["confirmation_id"] == x["id"]]
