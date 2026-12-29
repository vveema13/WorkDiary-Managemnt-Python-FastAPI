"""Time tracking: a start/stop timer per task (one running at a time) and time logged by hand.

Table `time_entries`: one row per stretch of work. A running timer has ended_at = NULL and minutes = NULL.
Scoped to the user through the task (task_id IN my tasks).
"""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime

from .db import mine
from .tasks import _require, now_str, rows

MAX_MINUTES = 24 * 60
_DUR = re.compile(r"^(?:(\d+(?:\.\d+)?)\s*h(?:ours?|rs?)?)?\s*(?:(\d+)\s*m(?:in(?:ute)?s?)?)?$")


def parse_duration(text: str) -> int:
    """'45m' '1h' '1h30m' '1h 30m' '1.5h' '90' (minutes) '1:30' → minutes."""
    t = (text or "").strip().lower().replace(" ", "")
    minutes = None
    if re.fullmatch(r"\d+", t):
        minutes = int(t)
    elif m := re.fullmatch(r"(\d+):(\d{1,2})", t):
        minutes = int(m.group(1)) * 60 + int(m.group(2))
    elif t and (m := _DUR.fullmatch(t)) and (m.group(1) or m.group(2)):
        minutes = round(float(m.group(1) or 0) * 60) + int(m.group(2) or 0)
    if not minutes or minutes <= 0:
        raise ValueError(f"Can't understand time '{text}'. Try 45m, 1h30m or 1.5h")
    if minutes > MAX_MINUTES:
        raise ValueError("That's more than 24 hours")
    return minutes


def fmt(minutes: int | None) -> str:
    m = int(minutes or 0)
    if m < 60:
        return f"{m}m"
    return f"{m // 60}h" + (f" {m % 60}m" if m % 60 else "")


def _mine_entries(c: sqlite3.Connection, alias: str = "e") -> str:
    return f"{alias}.task_id IN (SELECT id FROM tasks WHERE {mine(c)})"


def _elapsed(started_at: str, now: datetime | None = None) -> int:
    delta = (now or datetime.now()) - datetime.fromisoformat(started_at)
    return max(1, round(delta.total_seconds() / 60))


def running(c: sqlite3.Connection) -> dict | None:
    r = c.execute(f"SELECT e.*, t.title FROM time_entries e JOIN tasks t ON t.id = e.task_id "
                  f"WHERE {_mine_entries(c)} AND e.ended_at IS NULL ORDER BY e.id DESC LIMIT 1").fetchone()
    if not r:
        return None
    r = dict(r)
    r["elapsed"] = _elapsed(r["started_at"])
    return r


def start(c: sqlite3.Connection, task_id: int) -> str | None:
    """Start the timer on a task. Stops any other running timer; returns its task title if one was stopped."""
    t = _require(c, task_id)
    if t["status"] not in ("pending", "in_progress", "waiting", "on_hold"):
        raise ValueError("This task is finished; reopen it to track time")
    cur = running(c)
    if cur and cur["task_id"] == task_id:
        return None
    stopped = None
    if cur:
        stop(c)
        stopped = cur["title"]
    c.execute("INSERT INTO time_entries(task_id, started_at, created_at) VALUES (?,?,?)",
              (task_id, now_str(), now_str()))
    if t["status"] == "pending":                                  # starting work = in progress
        c.execute("UPDATE tasks SET status = 'in_progress', updated_at = ? WHERE id = ?", (now_str(), task_id))
    elif t["status"] == "on_hold":                                # starting work on a paused task resumes it
        from .tasks import update_task
        update_task(c, task_id, status="in_progress")
    return stopped


def stop(c: sqlite3.Connection, task_id: int | None = None, now: datetime | None = None) -> dict | None:
    """Stop the running timer (only if it's on `task_id`, when given). Returns the finished entry."""
    cur = running(c)
    if not cur or (task_id is not None and cur["task_id"] != task_id):
        return None
    minutes = min(_elapsed(cur["started_at"], now), MAX_MINUTES)
    end = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("UPDATE time_entries SET ended_at = ?, minutes = ? WHERE id = ?", (end, minutes, cur["id"]))
    cur.update(ended_at=end, minutes=minutes)
    return cur


def log(c: sqlite3.Connection, task_id: int, duration: str, day: str | None = None, note: str = "") -> int:
    """Add time worked by hand (e.g. after a meeting). Returns minutes added."""
    _require(c, task_id)
    minutes = parse_duration(duration)
    d = date.fromisoformat(day) if day else date.today()
    if d > date.today():
        raise ValueError("Can't log time on a future day")
    stamp = f"{d.isoformat()} {datetime.now():%H:%M:%S}" if d == date.today() else f"{d.isoformat()} 12:00:00"
    c.execute("INSERT INTO time_entries(task_id, started_at, ended_at, minutes, note, created_at) VALUES (?,?,?,?,?,?)",
              (task_id, stamp, stamp, minutes, (note or "").strip()[:200], now_str()))
    return minutes


def _get(c: sqlite3.Connection, entry_id: int) -> dict:
    r = c.execute(f"SELECT e.* FROM time_entries e WHERE e.id = ? AND {_mine_entries(c)}", (entry_id,)).fetchone()
    if not r:
        raise LookupError("Time entry not found")
    return dict(r)


def edit(c: sqlite3.Connection, entry_id: int, duration: str) -> int:
    e = _get(c, entry_id)
    if e["ended_at"] is None:
        raise ValueError("Stop the timer first")
    minutes = parse_duration(duration)
    c.execute("UPDATE time_entries SET minutes = ? WHERE id = ?", (minutes, entry_id))
    return e["task_id"]


def delete(c: sqlite3.Connection, entry_id: int) -> int:
    e = _get(c, entry_id)
    c.execute("DELETE FROM time_entries WHERE id = ?", (entry_id,))
    return e["task_id"]


def for_task(c: sqlite3.Connection, task_id: int) -> dict:
    _require(c, task_id)
    items = rows(c, "SELECT * FROM time_entries WHERE task_id = ? ORDER BY started_at DESC, id DESC", (task_id,))
    now = datetime.now()
    for e in items:
        e["shown"] = e["minutes"] if e["ended_at"] else _elapsed(e["started_at"], now)
    return {"entries": items, "total": sum(e["shown"] for e in items),
            "running": next((e for e in items if e["ended_at"] is None), None)}


def attach(c: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """t['time_total'] (minutes, running timer included) and t['timer_since'] (start time if running)."""
    ids = list({t["id"] for t in items})
    totals, since = {}, {}
    if ids:
        now = datetime.now()
        for r in c.execute(f"SELECT task_id, minutes, started_at, ended_at FROM time_entries "
                           f"WHERE task_id IN ({','.join('?' * len(ids))})", ids):
            m = r["minutes"] if r["ended_at"] else _elapsed(r["started_at"], now)
            totals[r["task_id"]] = totals.get(r["task_id"], 0) + m
            if r["ended_at"] is None:
                since[r["task_id"]] = r["started_at"]
    for t in items:
        t["time_total"] = totals.get(t["id"], 0)
        t["timer_since"] = since.get(t["id"])
    return items


def summary(c: sqlite3.Connection, start: date, end: date) -> dict:
    """Time per task for a period (by the day the work started)."""
    per = rows(c, f"SELECT t.id, t.title, t.status, SUM(e.minutes) AS minutes, COUNT(*) AS n "
                  f"FROM time_entries e JOIN tasks t ON t.id = e.task_id "
                  f"WHERE {mine(c, 't')} AND e.ended_at IS NOT NULL AND substr(e.started_at,1,10) BETWEEN ? AND ? "
                  "GROUP BY t.id ORDER BY minutes DESC", (start.isoformat(), end.isoformat()))
    by_day = rows(c, f"SELECT substr(e.started_at,1,10) AS d, SUM(e.minutes) AS minutes FROM time_entries e "
                     f"JOIN tasks t ON t.id = e.task_id WHERE {mine(c, 't')} AND e.ended_at IS NOT NULL "
                     "AND substr(e.started_at,1,10) BETWEEN ? AND ? GROUP BY d ORDER BY d",
                  (start.isoformat(), end.isoformat()))
    return {"tasks": per, "by_day": {r["d"]: r["minutes"] for r in by_day},
            "total": sum(r["minutes"] for r in per)}
