"""Export (JSON / CSV / Markdown) and SQLite backups."""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path

from . import config, db, tasks

TASK_COLUMNS = ["id", "title", "description", "priority", "status", "tags", "source", "plan_date",
                "original_date", "carry_count", "pinned", "due_date", "remind_at", "created_at", "updated_at",
                "completed_at", "next_step", "open_confirmations", "update_count", "last_update_at", "last_update"]
_MARK = {"done": "[x]", "pending": "[ ]", "in_progress": "[~]", "waiting": "[?]", "on_hold": "[=]", "dropped": "[-]"}


def _in_range(d: str | None, start: date | None, end: date | None) -> bool:
    if not d:
        return False
    return (not start or d >= start.isoformat()) and (not end or d <= end.isoformat())


def _own(c: sqlite3.Connection) -> str:
    return f"task_id IN (SELECT id FROM tasks WHERE {db.mine(c)})"


def export_json(c: sqlite3.Connection) -> str:
    return json.dumps({
        "exported_at": tasks.now_str(),
        "tasks": tasks.rows(c, f"SELECT * FROM tasks WHERE {db.mine(c)} ORDER BY id"),
        "task_events": tasks.rows(c, f"SELECT * FROM task_events WHERE {_own(c)} ORDER BY id"),
        "task_updates": tasks.rows(c, f"SELECT * FROM task_updates WHERE {_own(c)} ORDER BY id"),
        "confirmations": tasks.rows(c, f"SELECT * FROM confirmations WHERE {_own(c)} ORDER BY id"),
        "attachments": tasks.rows(c, f"SELECT * FROM attachments WHERE {_own(c)} ORDER BY id"),
        "milestones": tasks.rows(c, f"SELECT * FROM milestones WHERE {_own(c)} ORDER BY task_id, position"),
        "days": tasks.rows(c, f"SELECT date, notes, updated_at FROM day_entries WHERE {db.mine(c)} ORDER BY date"),
    }, indent=2, ensure_ascii=False)


def export_csv(c: sqlite3.Connection) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=TASK_COLUMNS, extrasaction="ignore")
    w.writeheader()
    items = tasks.attach_confirmations(c, tasks.attach_updates(c, tasks.rows(c, f"SELECT * FROM tasks WHERE {db.mine(c)} ORDER BY plan_date, id")))
    for t in items:
        t["open_confirmations"] = " | ".join((cf["what"] or "confirmation") + (f" (on {cf['waiting_on']})" if cf["waiting_on"] else "")
                                             for cf in t["confirms"])
    w.writerows(items)
    return buf.getvalue()


def export_markdown(c: sqlite3.Connection, start: date | None = None, end: date | None = None) -> str:
    all_tasks = tasks.rows(c, f"SELECT * FROM tasks WHERE {db.mine(c)} ORDER BY id")
    notes = {r["date"]: r["notes"] for r in tasks.rows(c, f"SELECT * FROM day_entries WHERE {db.mine(c)}")}
    updates: dict[int, list[dict]] = {}
    for u in tasks.rows(c, f"SELECT * FROM task_updates WHERE {_own(c)} ORDER BY id"):
        updates.setdefault(u["task_id"], []).append(u)
    confs: dict[int, list[dict]] = {}
    for cf in tasks.rows(c, f"SELECT * FROM confirmations WHERE {_own(c)} ORDER BY id"):
        confs.setdefault(cf["task_id"], []).append(cf)
    mss: dict[int, list[dict]] = {}
    for m in tasks.rows(c, f"SELECT * FROM milestones WHERE {_own(c)} ORDER BY task_id, position"):
        mss.setdefault(m["task_id"], []).append(m)
    days = sorted({t["plan_date"] for t in all_tasks} | set(notes))
    out = ["# Work Diary", f"_Exported {datetime.now():%Y-%m-%d %H:%M}_", ""]
    for d in days:
        if not _in_range(d, start, end):
            continue
        day_tasks = [t for t in all_tasks if t["plan_date"] == d]
        if not day_tasks and not notes.get(d, "").strip():
            continue
        out.append(f"## {date.fromisoformat(d):%A %d %B %Y}")
        for t in day_tasks:
            meta = [t["priority"]]
            if t["source"] == "unplanned":
                meta.append("came up")
            if t["due_date"]:
                meta.append(f"due {t['due_date']}")
            if t["carry_count"]:
                meta.append(f"carried {t['carry_count']}×")
            if t["completed_at"]:
                meta.append(f"done {t['completed_at'][:16]}")
            tags = " ".join("#" + x for x in t["tags"].split(",") if x)
            out.append(f"- {_MARK[t['status']]} {t['title']} _({', '.join(meta)})_ {tags}".rstrip())
            if t["description"]:
                out += [f"    > {ln}" for ln in t["description"].splitlines()]
            for i, m in enumerate(mss.get(t["id"], []), 1):
                out.append(f"    - 🏁 [{'x' if m['done_at'] else ' '}] {i}. {m['title']}"
                           + (f" (target {m['target_date']})" if m["target_date"] else "")
                           + (f" — done {m['done_at'][:10]}" if m["done_at"] else ""))
            for cf in confs.get(t["id"], []):
                facts = [f"{k}: {cf[f]}" for k, f in (("on", "waiting_on"), ("when", "trigger_condition"),
                                                     ("follow up", "follow_up_date")) if cf[f]]
                head = {"open": "⏳ blocked on" if cf["blocking"] else "⏳ awaiting",
                        "confirmed": f"✅ confirmed {(cf['resolved_at'] or '')[:16]}",
                        "cancelled": "✕ no longer needed"}[cf["status"]]
                out.append(f"    - {head}: {cf['what'] or 'confirmation'}" + (f" ({'; '.join(facts)})" if facts else "")
                           + (f" → {cf['answer']}" if cf["answer"] else ""))
            for u in updates.get(t["id"], []):
                out.append(f"    - 💬 {u['at'][:16]} — {u['text'].replace(chr(10), ' ')}")
        if notes.get(d, "").strip():
            out += ["", "**Notes**", "", notes[d].strip()]
        out.append("")
    return "\n".join(out)


def backup_db(dest_dir: Path | None = None, keep: int = 30) -> Path:
    """Consistent online copy of the SQLite DB (safe while the server is running). Keeps the newest `keep`."""
    dest_dir = dest_dir or config.BACKUP_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"workdiary-{datetime.now():%Y%m%d-%H%M%S}.db"
    src = db.connect()
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    for old in sorted(dest_dir.glob("workdiary-*.db"))[:-keep]:
        old.unlink()
    mirror_attachments(dest_dir / "attachments")
    return dest


def mirror_attachments(dest: Path) -> int:
    """Copy attached documents that aren't in the backup folder yet (files never change once stored, so
    copying new ones is enough). Files deleted in the app are kept in the backup on purpose."""
    import shutil
    src = config.DATA_DIR / "attachments"
    n = 0
    if not src.is_dir():
        return 0
    for f in src.rglob("*"):
        if f.is_file():
            target = dest / f.relative_to(src)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
                n += 1
    return n
