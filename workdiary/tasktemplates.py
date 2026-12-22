"""Task templates: save a task (with its milestone names) and start new tasks from it.

e.g. "New bot onboarding" = title, notes, tags, priority + milestones Bot dev → SIP → Testing → UAT → Go-live.
"""
from __future__ import annotations

import sqlite3
from datetime import date

from . import milestones
from .db import mine, uid
from .tasks import _note, _require, add_task, now_str, rows


def save_from_task(c: sqlite3.Connection, task_id: int, name: str = "") -> int:
    t = _require(c, task_id)
    name = (name or t["title"]).strip()[:80]
    if not name:
        raise ValueError("Give the template a name")
    ms = "\n".join(m["title"] for m in milestones.for_task(c, task_id))
    existing = c.execute(f"SELECT id FROM task_templates WHERE {mine(c)} AND name = ? COLLATE NOCASE", (name,)).fetchone()
    if existing:                                   # same name: update it
        c.execute("UPDATE task_templates SET title = ?, description = ?, priority = ?, tags = ?, milestones = ? "
                  "WHERE id = ?", (t["title"], t["description"], t["priority"], t["tags"], ms, existing["id"]))
        return existing["id"]
    cur = c.execute("INSERT INTO task_templates(user_id, name, title, description, priority, tags, milestones, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (uid(c), name, t["title"], t["description"], t["priority"], t["tags"], ms, now_str()))
    return cur.lastrowid


def get(c: sqlite3.Connection, tpl_id: int) -> dict:
    r = c.execute(f"SELECT * FROM task_templates WHERE id = ? AND {mine(c)}", (tpl_id,)).fetchone()
    if not r:
        raise LookupError("Template not found")
    return dict(r)


def list_all(c: sqlite3.Connection) -> list[dict]:
    out = rows(c, f"SELECT * FROM task_templates WHERE {mine(c)} ORDER BY name COLLATE NOCASE")
    for t in out:
        t["ms_list"] = [x for x in (t["milestones"] or "").split("\n") if x.strip()]
    return out


def use(c: sqlite3.Connection, tpl_id: int, title: str = "", plan_date: str | None = None) -> int:
    """Create a new task from a template (on `plan_date`, default today). Returns the task id."""
    tpl = get(c, tpl_id)
    if plan_date:
        date.fromisoformat(plan_date)
    tid = add_task(c, (title or tpl["title"]).strip() or tpl["title"], description=tpl["description"],
                   priority=tpl["priority"], tags=tpl["tags"], plan_date=plan_date)
    if (tpl["milestones"] or "").strip():
        milestones.add(c, tid, tpl["milestones"])
    _note(c, tid, f"📋 Started from template “{tpl['name']}”")
    return tid


def delete(c: sqlite3.Connection, tpl_id: int) -> str:
    tpl = get(c, tpl_id)
    c.execute("DELETE FROM task_templates WHERE id = ?", (tpl_id,))
    return tpl["name"]
