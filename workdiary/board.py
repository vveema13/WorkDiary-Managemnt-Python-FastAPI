"""Week board: the week as 7 day columns. Drag a task to another day (or use its Move menu).

Where a task shows:
- open (to do / in progress / blocked) → the column of its planned day
- done → the column of the day it was finished
- open from before this week → the "Earlier, not done" column (only when the week has today in it, or is later)
Dropped tasks don't show. Milestone targets are listed under their day.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import milestones, recurring, timetrack
from .db import mine
from .tasks import ORDER_SQL, rows, today


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


@dataclass
class Column:
    day: date
    is_today: bool
    is_past: bool
    open: list[dict] = field(default_factory=list)
    done: list[dict] = field(default_factory=list)
    targets: list[dict] = field(default_factory=list)   # milestones aimed at this day

    @property
    def count(self) -> int:
        return len(self.open) + len(self.done)


@dataclass
class Week:
    start: date
    end: date
    columns: list[Column]
    earlier: list[dict] | None                          # None = column not shown (past weeks)
    today: date

    @property
    def has_today(self) -> bool:
        return self.start <= self.today <= self.end


def week(c: sqlite3.Connection, anchor: date | None = None) -> Week:
    t0 = today()
    start = week_start(anchor or t0)
    end = start + timedelta(days=6)
    s, e = start.isoformat(), end.isoformat()
    if start <= t0 <= end:
        recurring.materialize(c, t0)
    M = mine(c)
    cols = [Column(day=start + timedelta(days=i), is_today=start + timedelta(days=i) == t0,
                   is_past=start + timedelta(days=i) < t0) for i in range(7)]
    by_day = {col.day.isoformat(): col for col in cols}

    opened = rows(c, f"SELECT * FROM tasks WHERE {M} AND status IN ('pending','in_progress','waiting','on_hold') "
                     f"AND plan_date BETWEEN ? AND ? ORDER BY {ORDER_SQL}", (s, e))
    done = rows(c, f"SELECT * FROM tasks WHERE {M} AND status = 'done' AND substr(completed_at,1,10) BETWEEN ? AND ? "
                   "ORDER BY completed_at", (s, e))
    earlier = None
    if end >= t0:
        earlier = rows(c, f"SELECT * FROM tasks WHERE {M} AND status IN ('pending','in_progress','waiting') "
                          f"AND plan_date < ? ORDER BY plan_date DESC, {ORDER_SQL}", (s,))
    for t in opened:
        by_day[t["plan_date"]].open.append(t)
    for t in done:
        by_day[t["completed_at"][:10]].done.append(t)
    for m in rows(c, "SELECT m.*, t.title AS task_title FROM milestones m JOIN tasks t ON t.id = m.task_id "
                     f"WHERE {mine(c, 't')} AND m.target_date BETWEEN ? AND ? AND t.status != 'dropped' "
                     "ORDER BY m.target_date, m.position", (s, e)):
        by_day[m["target_date"]].targets.append(m)

    everything = opened + done + (earlier or [])
    milestones.attach(c, everything, t0)
    recurring.attach(c, everything)
    timetrack.attach(c, everything)
    return Week(start=start, end=end, columns=cols, earlier=earlier, today=t0)
