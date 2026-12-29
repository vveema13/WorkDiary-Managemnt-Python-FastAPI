"""Repeating tasks.

A rule (table `recurrences`) says when a task comes back: every day, every weekday, on chosen weekdays, or on a
day of the month. Each occurrence is an ordinary task with `recurrence_id` set and `original_date` = its day.

- On a day the rule matches, `materialize()` creates that day's copy, copied from the most recent occurrence
  (title, description, priority, tags, milestone names, and the due date shifted by the same number of days).
  Edit the latest copy and the next ones follow.
- No pile-up: while the previous copy is still open, no new copy is made (it carries forward instead).
- `materialize()` runs when Today is shown (web, CLI, digests) and every minute in the scheduler.
"""
from __future__ import annotations

import calendar
import sqlite3
from datetime import date, timedelta

from .db import mine, uid
from .tasks import OPEN_STATUSES, _note, _require, add_task, now_str, rows, today

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_DAY_NAMES = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu", "friday": "fri",
              "saturday": "sat", "sunday": "sun", "tues": "tue", "thur": "thu", "thurs": "thu"}


def parse_rule(text: str, start: date | None = None) -> str:
    """'day' | 'weekday' | 'week' | 'mon,thu' | 'month' | 'month:15' | 'month:last' (also 'daily', 'weekly:…',
    'monthly:…') → the stored form: 'daily', 'weekdays', 'weekly:mon,thu', 'monthly:15', 'monthly:last'."""
    start = start or today()
    t = (text or "").strip().lower().replace(" ", "")
    for prefix in ("every:", "every"):
        if t.startswith(prefix):
            t = t[len(prefix):]
    if t in ("day", "daily", "everyday"):
        return "daily"
    if t in ("weekday", "weekdays", "workday", "workdays"):
        return "weekdays"
    if t in ("week", "weekly"):
        return f"weekly:{DAYS[start.weekday()]}"
    if t in ("month", "monthly"):
        return f"monthly:{start.day}"
    kind, _, arg = t.partition(":")
    if kind in ("month", "monthly"):
        if arg == "last":
            return "monthly:last"
        if arg.isdigit() and 1 <= int(arg) <= 31:
            return f"monthly:{int(arg)}"
        raise ValueError("Monthly needs a day 1–31 or 'last', e.g. every:month:15")
    days_part = arg if kind in ("week", "weekly") else t
    days = []
    for d in filter(None, days_part.split(",")):
        d = _DAY_NAMES.get(d, d[:3])
        if d not in DAYS:
            raise ValueError(f"Can't understand repeat '{text}'. Try every:day, every:weekday, every:mon,thu, "
                             "every:month:15 or every:month:last")
        days.append(d)
    if not days:
        raise ValueError(f"Can't understand repeat '{text}'")
    return "weekly:" + ",".join(sorted(set(days), key=DAYS.index))


def describe(rule: str) -> str:
    if rule == "daily":
        return "Every day"
    if rule == "weekdays":
        return "Every weekday"
    kind, _, arg = rule.partition(":")
    if kind == "weekly":
        days = arg.split(",")
        return "Every " + ", ".join(d.capitalize() for d in days)
    if kind == "monthly":
        if arg == "last":
            return "Monthly, last day"
        n = int(arg)
        suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"Monthly on the {n}{suffix}"
    return rule


def occurs_on(rule: str, d: date) -> bool:
    if rule == "daily":
        return True
    if rule == "weekdays":
        return d.weekday() < 5
    kind, _, arg = rule.partition(":")
    if kind == "weekly":
        return DAYS[d.weekday()] in arg.split(",")
    if kind == "monthly":
        last = calendar.monthrange(d.year, d.month)[1]
        if arg == "last":
            return d.day == last
        return d.day == min(int(arg), last)          # the 31st in a 30-day month → the 30th
    return False


def next_dates(rule: str, after: date, n: int = 3) -> list[date]:
    out, d = [], after
    for _ in range(400):
        d += timedelta(days=1)
        if occurs_on(rule, d):
            out.append(d)
            if len(out) == n:
                break
    return out


# --------------------------------------------------------------------------- rules

def _rule_of(c: sqlite3.Connection, rid: int | None) -> dict | None:
    if not rid:
        return None
    r = c.execute(f"SELECT * FROM recurrences WHERE id = ? AND {mine(c)}", (rid,)).fetchone()
    return dict(r) if r else None


def for_task(c: sqlite3.Connection, task_id: int) -> dict | None:
    t = _require(c, task_id)
    r = _rule_of(c, t.get("recurrence_id"))
    if r:
        r["label"] = describe(r["rule"])
        r["next"] = next_dates(r["rule"], today())
    return r


def set_repeat(c: sqlite3.Connection, task_id: int, rule_text: str, until: str | None = None) -> str:
    """Make a task repeat (or change how). The task becomes the first occurrence. Returns the readable rule."""
    t = _require(c, task_id)
    rule = parse_rule(rule_text, date.fromisoformat(t["plan_date"]))
    until = (until or "").strip() or None
    if until:
        date.fromisoformat(until)
        if until < t["plan_date"]:
            raise ValueError("'Until' is before the task's date")
    existing = _rule_of(c, t.get("recurrence_id"))
    if existing:
        c.execute("UPDATE recurrences SET rule = ?, until = ?, active = 1 WHERE id = ?", (rule, until, existing["id"]))
    else:
        cur = c.execute("INSERT INTO recurrences(user_id, rule, start_date, until, active, created_at) "
                        "VALUES (?,?,?,?,1,?)", (uid(c), rule, t["plan_date"], until, now_str()))
        c.execute("UPDATE tasks SET recurrence_id = ? WHERE id = ?", (cur.lastrowid, task_id))
    _note(c, task_id, f"↻ Repeats: {describe(rule)}" + (f" until {until}" if until else ""))
    return describe(rule)


def stop(c: sqlite3.Connection, task_id: int) -> None:
    """No more copies. Existing ones stay as they are."""
    t = _require(c, task_id)
    r = _rule_of(c, t.get("recurrence_id"))
    if not r:
        raise ValueError("This task doesn't repeat")
    c.execute("UPDATE recurrences SET active = 0 WHERE id = ?", (r["id"],))
    _note(c, task_id, "↻ Stopped repeating")


def list_rules(c: sqlite3.Connection) -> list[dict]:
    """Every active rule with its latest occurrence (for the Repeating page)."""
    out = []
    for r in rows(c, f"SELECT * FROM recurrences WHERE {mine(c)} AND active = 1 ORDER BY id"):
        latest = c.execute(f"SELECT * FROM tasks WHERE {mine(c)} AND recurrence_id = ? "
                           "ORDER BY original_date DESC, id DESC LIMIT 1", (r["id"],)).fetchone()
        if not latest:
            continue
        r.update(label=describe(r["rule"]), latest=dict(latest), next=next_dates(r["rule"], today()))
        out.append(r)
    return out


def materialize(c: sqlite3.Connection, day: date | None = None) -> list[int]:
    """Create `day`'s copy of every rule that falls on it (once). Returns the new task ids."""
    from . import milestones
    day = day or today()
    d = day.isoformat()
    made = []
    for r in rows(c, f"SELECT * FROM recurrences WHERE {mine(c)} AND active = 1 AND start_date <= ? "
                     "AND (until IS NULL OR until >= ?)", (d, d)):
        if not occurs_on(r["rule"], day):
            continue
        latest = c.execute(f"SELECT * FROM tasks WHERE {mine(c)} AND recurrence_id = ? "
                           "ORDER BY original_date DESC, id DESC LIMIT 1", (r["id"],)).fetchone()
        if not latest:                                   # every copy was deleted: the rule has nothing to copy
            c.execute("UPDATE recurrences SET active = 0 WHERE id = ?", (r["id"],))
            continue
        latest = dict(latest)
        if latest["original_date"] >= d or latest["plan_date"] >= d:
            continue                                     # already there (or the latest copy sits on/after today)
        if latest["status"] in OPEN_STATUSES or latest["status"] in ("waiting", "on_hold"):
            continue                                     # previous one still open: it carries forward instead
        due = None
        if latest["due_date"]:
            shift = date.fromisoformat(latest["due_date"]) - date.fromisoformat(latest["original_date"])
            due = (day + shift).isoformat()
        tid = add_task(c, latest["title"], description=latest["description"], priority=latest["priority"],
                       tags=latest["tags"], source="planned", plan_date=d, due_date=due)
        c.execute("UPDATE tasks SET recurrence_id = ? WHERE id = ?", (r["id"], tid))
        titles = [m["title"] for m in milestones.for_task(c, latest["id"])]
        if titles:
            milestones.add(c, tid, "\n".join(titles))
        _note(c, tid, f"↻ {describe(r['rule'])} (previous: #{latest['id']})")
        made.append(tid)
    return made


def attach(c: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """t['repeat'] = readable rule for tasks whose rule is still active."""
    ids = {t.get("recurrence_id") for t in items if t.get("recurrence_id")}
    labels = {}
    if ids:
        for r in rows(c, f"SELECT id, rule FROM recurrences WHERE {mine(c)} AND active = 1 AND id IN "
                         f"({','.join('?' * len(ids))})", list(ids)):
            labels[r["id"]] = describe(r["rule"])
    for t in items:
        t["repeat"] = labels.get(t.get("recurrence_id"))
    return items
