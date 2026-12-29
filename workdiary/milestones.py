"""Milestones: an ordered checklist of stages inside one task, each with a target date and a done date.

e.g. Ubona: Bot development -> SIP trunking -> Testing -> Operation team testing -> UAT sign-off -> Go live

The "current" milestone is the first one not done yet. Ticking / unticking a milestone is written to the
task's timeline (without changing the task's status), so the history shows when each stage was reached.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date

from .db import mine
from .tasks import _note, _require, now_str, rows, today

_SPLIT = re.compile(r"\s*(?:->|→|=>|\n|\r)\s*")


def parse_titles(text: str) -> list[str]:
    """'A -> B -> C' or one per line (bullets / numbering stripped)."""
    out = []
    for part in _SPLIT.split(text or ""):
        part = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", part).strip()
        if part:
            out.append(part[:200])
    return out


def _get(c: sqlite3.Connection, mid: int) -> dict:
    r = c.execute(f"SELECT * FROM milestones WHERE id = ? AND task_id IN (SELECT id FROM tasks WHERE {mine(c)})", (mid,)).fetchone()
    if not r:
        raise LookupError(f"Milestone {mid} not found")
    return dict(r)


def for_task(c: sqlite3.Connection, task_id: int) -> list[dict]:
    return rows(c, f"SELECT * FROM milestones WHERE task_id = ? AND task_id IN (SELECT id FROM tasks WHERE {mine(c)}) ORDER BY position, id", (task_id,))


def _renumber(c: sqlite3.Connection, task_id: int) -> None:
    for i, m in enumerate(for_task(c, task_id), 1):
        c.execute("UPDATE milestones SET position = ? WHERE id = ?", (i, m["id"]))


def _iso(d) -> str | None:
    if not d:
        return None
    return date.fromisoformat(str(d)[:10]).isoformat()        # validates; raises ValueError on junk


def add(c: sqlite3.Connection, task_id: int, text: str, target_date: str | None = None,
        after: int | None = None) -> list[int]:
    """Add milestones (one, or several from 'A -> B -> C'). Returns their ids.

    after: None = at the end · 0 = at the start · a milestone id = right after that milestone."""
    _require(c, task_id)
    titles = parse_titles(text)
    if not titles:
        raise ValueError("Type at least one milestone, e.g. Testing -> UAT sign-off -> Go live")
    target = _iso(target_date)
    _renumber(c, task_id)                                   # positions 1..n with no gaps
    if after is None:
        start = c.execute("SELECT COALESCE(MAX(position), 0) FROM milestones WHERE task_id = ?", (task_id,)).fetchone()[0]
    else:
        if after == 0:
            start = 0
        else:
            ref = _get(c, after)
            if ref["task_id"] != task_id:
                raise ValueError("That milestone belongs to another task")
            start = ref["position"]
        c.execute("UPDATE milestones SET position = position + ? WHERE task_id = ? AND position > ?",
                  (len(titles), task_id, start))
    ids = []
    for i, title in enumerate(titles, 1):
        cur = c.execute("INSERT INTO milestones(task_id, position, title, target_date, created_at) VALUES (?,?,?,?,?)",
                        (task_id, start + i, title, target if len(titles) == 1 else None, now_str()))
        ids.append(cur.lastrowid)
    _note(c, task_id, "🏁 Milestones added: " + " → ".join(titles))
    c.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now_str(), task_id))
    return ids


def copy_from(c: sqlite3.Connection, task_id: int, from_task: int) -> list[int]:
    """Reuse another task's milestone titles (targets/done dates are not copied)."""
    _require(c, task_id)
    _require(c, from_task)
    src = for_task(c, from_task)
    if not src:
        raise ValueError(f"Task #{from_task} has no milestones to copy")
    return add(c, task_id, "\n".join(m["title"] for m in src))


def set_done(c: sqlite3.Connection, mid: int, done: bool = True, on: str | None = None) -> dict:
    """Tick (done on `on`, default today) or untick a milestone. Returns the updated row."""
    m = _get(c, mid)
    ms = for_task(c, m["task_id"])
    n, total = next(i for i, x in enumerate(ms, 1) if x["id"] == mid), len(ms)
    if done:
        when = (_iso(on) + " " + now_str()[11:]) if on else now_str()
        if _iso(on) and _iso(on) > today().isoformat():
            raise ValueError("Done date can't be in the future")
        c.execute("UPDATE milestones SET done_at = ? WHERE id = ?", (when, mid))
        left = sum(1 for x in ms if not x["done_at"] and x["id"] != mid)
        _note(c, m["task_id"], f"🏁 Milestone {n} of {total} done: {m['title']}"
              + ("" if not on or _iso(on) == today().isoformat() else f" (on {date.fromisoformat(_iso(on)):%d %b})")
              + (" · all milestones done" if left == 0 else ""))
    elif m["done_at"]:
        c.execute("UPDATE milestones SET done_at = NULL WHERE id = ?", (mid,))
        _note(c, m["task_id"], f"↺ Milestone {n} of {total} reopened: {m['title']}")
    c.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now_str(), m["task_id"]))
    return _get(c, mid)


def _dt(v: str) -> str:
    """'2026-12-24T10:30' / '2026-12-24 10:30' -> '2026-12-24 10:30' (validated)."""
    from datetime import datetime
    return datetime.fromisoformat(v.strip().replace(" ", "T")).strftime("%Y-%m-%d %H:%M")


def set_reminder(c: sqlite3.Connection, mid: int, at: str | None, note: str = "") -> None:
    """One-off reminder for a milestone ('' / None clears it)."""
    _get(c, mid)
    c.execute("UPDATE milestones SET remind_at = ?, remind_note = ?, reminded_at = NULL WHERE id = ?",
              (_dt(at) if at else None, (note or "").strip()[:300] or None, mid))


def edit(c: sqlite3.Connection, mid: int, *, title: str | None = None, target_date: str | None = None,
         done_date: str | None = None, warn_days: int | None = None) -> None:
    """Rename / change target date / correct the done date ('' clears a date) / days of advance warning."""
    m = _get(c, mid)
    if warn_days is not None:
        if not 0 <= warn_days <= 60:
            raise ValueError("Warning days must be between 0 and 60")
        c.execute("UPDATE milestones SET warn_days = ? WHERE id = ?", (warn_days, mid))
    if title is not None:
        if not title.strip():
            raise ValueError("Milestone name can't be empty")
        c.execute("UPDATE milestones SET title = ? WHERE id = ?", (title.strip()[:200], mid))
    if target_date is not None:
        c.execute("UPDATE milestones SET target_date = ? WHERE id = ?", (_iso(target_date), mid))
    if done_date is not None:
        if done_date == "":
            if m["done_at"]:
                set_done(c, mid, False)
        elif not m["done_at"]:
            set_done(c, mid, True, done_date)
        else:
            if _iso(done_date) > today().isoformat():
                raise ValueError("Done date can't be in the future")
            c.execute("UPDATE milestones SET done_at = ? WHERE id = ?", (_iso(done_date) + m["done_at"][10:], mid))


def reorder(c: sqlite3.Connection, task_id: int, ids: list[int]) -> None:
    """Save a new order (e.g. after drag and drop). `ids` must be exactly this task's milestones."""
    current = {m["id"] for m in for_task(c, task_id)}
    if set(ids) != current or len(ids) != len(current):
        raise ValueError("The milestone list changed meanwhile. Reload the page and try again.")
    for pos, mid in enumerate(ids, 1):
        c.execute("UPDATE milestones SET position = ? WHERE id = ?", (pos, mid))


def move(c: sqlite3.Connection, mid: int, step: int) -> None:
    """Move one place up (-1) or down (+1)."""
    m = _get(c, mid)
    ms = for_task(c, m["task_id"])
    i = next(i for i, x in enumerate(ms) if x["id"] == mid)
    j = i + (1 if step > 0 else -1)
    if 0 <= j < len(ms):
        ms[i], ms[j] = ms[j], ms[i]
        for pos, x in enumerate(ms, 1):
            c.execute("UPDATE milestones SET position = ? WHERE id = ?", (pos, x["id"]))


def delete(c: sqlite3.Connection, mid: int) -> int:
    m = _get(c, mid)
    c.execute("DELETE FROM milestones WHERE id = ?", (mid,))
    _renumber(c, m["task_id"])
    return m["task_id"]


def summarize(ms: list[dict], day: date | None = None) -> dict:
    """Progress facts for one task's milestones."""
    d = (day or today()).isoformat()
    done = sum(1 for m in ms if m["done_at"])
    current = next((m for m in ms if not m["done_at"]), None)
    for i, m in enumerate(ms, 1):
        m["n"] = i
        m["late"] = bool(not m["done_at"] and m["target_date"] and m["target_date"] < d)
        m["due_today"] = bool(not m["done_at"] and m["target_date"] == d)
        m["days_left"] = ((date.fromisoformat(m["target_date"]) - date.fromisoformat(d)).days
                          if m["target_date"] and not m["done_at"] else None)
        m["reminder_set"] = bool(m.get("remind_at") and not m.get("reminded_at") and not m["done_at"])
        m["is_current"] = current is not None and m["id"] == current["id"]
        # done after the target date?
        m["done_late"] = bool(m["done_at"] and m["target_date"] and m["done_at"][:10] > m["target_date"])
    return {"milestones": ms, "ms_total": len(ms), "ms_done": done, "ms_current": current,
            "ms_late": [m for m in ms if m["late"]]}


def attach(c: sqlite3.Connection, items: list[dict], day: date | None = None) -> list[dict]:
    """t['milestones'], t['ms_total'], t['ms_done'], t['ms_current'], t['ms_late'] — one query for the list."""
    ids = list({t["id"] for t in items})
    by_task: dict[int, list[dict]] = {}
    if ids:
        for m in rows(c, f"SELECT * FROM milestones WHERE task_id IN ({','.join('?' * len(ids))}) "
                         "ORDER BY task_id, position, id", ids):
            by_task.setdefault(m["task_id"], []).append(m)
    for t in items:
        t.update(summarize(by_task.get(t["id"], []), day))
    return items


def due(c: sqlite3.Connection, day: date | None = None) -> list[dict]:
    """Not-done milestones whose target date is today or past, on tasks that are still open."""
    d = (day or today()).isoformat()
    return rows(c, "SELECT m.*, t.title AS task_title, t.priority FROM milestones m JOIN tasks t ON t.id = m.task_id "
                   f"WHERE {mine(c, 't')} AND m.done_at IS NULL AND m.target_date IS NOT NULL AND m.target_date <= ? "
                   "AND t.status IN ('pending', 'in_progress', 'waiting', 'on_hold') ORDER BY m.target_date, t.id", (d,))


def alerts(c: sqlite3.Connection, day: date | None = None) -> list[dict]:
    """Not-done milestones (open tasks) whose target is within their warning window, today, or past.
    Each has days_left (negative = late). Used by the daily alert and the morning digest."""
    day = day or today()
    out = []
    for m in rows(c, "SELECT m.*, t.title AS task_title, t.priority FROM milestones m JOIN tasks t ON t.id = m.task_id "
                     f"WHERE {mine(c, 't')} AND m.done_at IS NULL AND m.target_date IS NOT NULL "
                     "AND t.status IN ('pending', 'in_progress', 'waiting', 'on_hold') ORDER BY m.target_date, t.id"):
        left = (date.fromisoformat(m["target_date"]) - day).days
        if left <= m["warn_days"]:
            m["days_left"] = left
            out.append(m)
    return out


def due_reminders(c: sqlite3.Connection, now: str) -> list[dict]:
    """One-off milestone reminders whose time has come (not done, open task, not sent yet)."""
    return rows(c, "SELECT m.*, t.title AS task_title, t.priority FROM milestones m JOIN tasks t ON t.id = m.task_id "
                   f"WHERE {mine(c, 't')} AND m.remind_at IS NOT NULL AND m.reminded_at IS NULL AND m.remind_at <= ? "
                   "AND m.done_at IS NULL AND t.status IN ('pending', 'in_progress', 'waiting', 'on_hold')", (now,))


def left_text(days_left: int) -> str:
    if days_left < 0:
        return f"late by {-days_left} day{'s' if days_left < -1 else ''}"
    if days_left == 0:
        return "target is today"
    return f"{days_left} day{'s' if days_left > 1 else ''} left"


def sources(c: sqlite3.Connection, exclude: int | None = None) -> list[dict]:
    """Tasks whose milestones can be copied (for the 'copy from' picker)."""
    return rows(c, "SELECT t.id, t.title, COUNT(m.id) AS n FROM tasks t JOIN milestones m ON m.task_id = t.id "
                   f"WHERE {mine(c, 't')} AND t.id != ? GROUP BY t.id ORDER BY MAX(m.id) DESC LIMIT 50", (exclude or 0,))
