"""Core logic: tasks CRUD, quick-capture parsing, carry-forward, day views, search, stats.

Every function takes an open sqlite3 connection so the web UI, the CLI and the scheduler share it.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from .db import get_settings, mine, uid

PRIORITIES = ("high", "medium", "low")
STATUSES = ("pending", "in_progress", "waiting", "on_hold", "done", "dropped")
OPEN_STATUSES = ("pending", "in_progress")          # actionable now; "waiting" = blocked, "on_hold" = paused
LIVE_STATUSES = ("pending", "in_progress", "waiting", "on_hold")  # not finished
SOURCES = ("planned", "unplanned")

OPEN_SQL = "status IN ('pending','in_progress')"
ORDER_SQL = (
    "CASE status WHEN 'in_progress' THEN 0 ELSE 1 END, "
    "CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
    "COALESCE(due_date, '9999-12-31'), id"
)

_WEEKDAYS = {
    "mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}
_PRIO_TOKENS = {
    "!h": "high", "!high": "high", "!!": "high", "p:h": "high", "p:high": "high",
    "!m": "medium", "!med": "medium", "!medium": "medium", "p:m": "medium", "p:med": "medium",
    "p:medium": "medium",
    "!l": "low", "!low": "low", "p:l": "low", "p:low": "low",
}


# --------------------------------------------------------------------------- helpers

def today() -> date:
    return date.today()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def rows(c: sqlite3.Connection, sql: str, params: tuple | dict = ()) -> list[dict]:
    return [dict(r) for r in c.execute(sql, params)]


def normalize_tags(raw: str | None) -> str:
    parts = re.split(r"[,\s]+", raw or "")
    return ",".join(sorted({p.strip().lstrip("#").lower() for p in parts if p.strip().lstrip("#")}))


def parse_day(token: str, base: date | None = None) -> date | None:
    """'today', 'tomorrow', 'yesterday', '+3', '-1', '+2w', 'fri', '2026-12-24' -> date (or None)."""
    base = base or today()
    t = token.strip().lower()
    if not t:
        return None
    if t in ("today", "tod"):
        return base
    if t in ("tomorrow", "tom", "tmr"):
        return base + timedelta(days=1)
    if t in ("yesterday", "yest"):
        return base - timedelta(days=1)
    m = re.fullmatch(r"([+-])(\d+)([dw]?)", t)
    if m:
        n = int(m.group(2)) * (7 if m.group(3) == "w" else 1)
        return base + timedelta(days=n if m.group(1) == "+" else -n)
    if t in _WEEKDAYS:
        ahead = (_WEEKDAYS[t] - base.weekday()) % 7 or 7  # always the *next* such day
        return base + timedelta(days=ahead)
    try:
        return date.fromisoformat(t)
    except ValueError:
        return None


def parse_time(token: str) -> str | None:
    """'15:30', '3pm', '3:30pm', '9' -> 'HH:MM' (or None)."""
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", token.strip().lower())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3):
        if not 1 <= h <= 12:
            return None
        h = (h % 12) + (12 if m.group(3) == "pm" else 0)
    if not (0 <= h < 24 and 0 <= mi < 60):
        return None
    return f"{h:02d}:{mi:02d}"


_RELATIVE_RE = re.compile(r"\+?(\d+)\s*(m|min|mins|minutes?|h|hr|hrs|hours?)")


def parse_remind(text: str, now: datetime | None = None) -> str | None:
    """Reminder time -> 'YYYY-MM-DD HH:MM'. Returns None for 'none'/'clear'; raises ValueError if unclear.

    Accepts: '30m', '+1h', '2 hours', '16:30' / '4pm' (today, or tomorrow if already past),
    'tomorrow 10am', 'fri 9:30', '2026-12-24 15:00', '2026-12-24T15:00' (from a datetime picker).
    """
    now = now or datetime.now()
    t = text.strip().lower().lstrip("@")
    if t in ("", "none", "clear", "off", "no"):
        return None
    if m := _RELATIVE_RE.fullmatch(t):
        n = int(m.group(1))
        delta = timedelta(hours=n) if m.group(2).startswith("h") else timedelta(minutes=n)
        return (now + delta).strftime("%Y-%m-%d %H:%M")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}(:\d{2})?", t):
        return datetime.strptime(t[:16].replace("t", " "), "%Y-%m-%d %H:%M").strftime("%Y-%m-%d %H:%M")
    parts = t.split()
    if len(parts) == 1 and (tm := parse_time(t)):
        when = datetime.combine(now.date(), datetime.strptime(tm, "%H:%M").time())
        if when <= now:
            when += timedelta(days=1)
        return when.strftime("%Y-%m-%d %H:%M")
    if len(parts) == 2 and (d := parse_day(parts[0], now.date())) and (tm := parse_time(parts[1])):
        return f"{d.isoformat()} {tm}"
    raise ValueError(f"Can't understand reminder time '{text}' (try 30m, 2h, 16:30, tomorrow 10am)")


# --------------------------------------------------------------------------- quick capture

@dataclass
class Capture:
    title: str
    priority: str = "medium"
    tags: str = ""
    due_date: str | None = None
    plan_date: str | None = None
    remind_at: str | None = None
    pinned: bool = False
    waiting: str | None = None  # None | "track" (work continues) | "block"
    repeat: str | None = None   # 'every:mon' etc. → recurring.set_repeat


def parse_capture(text: str, base: date | None = None, now: datetime | None = None) -> Capture:
    """Parse one line like 'Fix invoice export !high #billing due:fri on:tomorrow @15:30 !pin'."""
    base = base or today()
    words: list[str] = []
    tags: list[str] = []
    prio, due, plan, remind_time, remind_abs, pinned, waiting = "medium", None, None, None, None, False, None
    repeat = None
    for tok in text.split():
        low = tok.lower()
        if low in _PRIO_TOKENS:
            prio = _PRIO_TOKENS[low]
            continue
        if low in ("!pin", "!pinned", "p:pin"):
            pinned = True
            continue
        if low in ("!wait", "!waiting", "!confirm"):
            waiting = waiting or "track"
            continue
        if low in ("!blocked", "!block"):
            waiting = "block"
            continue
        if tok.startswith("@") and _RELATIVE_RE.fullmatch(low[1:]):  # @30m, @2h
            remind_abs = parse_remind(low[1:], now)
            continue
        if tok.startswith("#") and len(tok) > 1:
            tags.append(tok[1:])
            continue
        if low.startswith("due:") and (d := parse_day(low[4:], base)):
            due = d
            continue
        if low.startswith("every:") and len(low) > 6:
            repeat = low
            continue
        if low.startswith("on:") and (d := parse_day(low[3:], base)):
            plan = d
            continue
        if tok.startswith("@") and len(tok) > 1 and (tm := parse_time(low[1:])):
            remind_time = tm
            continue
        words.append(tok)
    title = " ".join(words).strip()
    if not title:
        raise ValueError("Task title is empty")
    remind_at = f"{(plan or base).isoformat()} {remind_time}" if remind_time else remind_abs
    return Capture(
        title=title,
        priority=prio,
        tags=normalize_tags(",".join(tags)),
        due_date=due.isoformat() if due else None,
        plan_date=plan.isoformat() if plan else None,
        remind_at=remind_at,
        pinned=pinned,
        waiting=waiting,
        repeat=repeat,
    )


def default_source(c: sqlite3.Connection, at: datetime | None = None) -> str:
    """Before the plan cutoff you're planning; after it, new things 'came up today'."""
    cutoff = get_settings(c).get("plan_cutoff", "11:00")
    return "planned" if (at or datetime.now()).strftime("%H:%M") < cutoff else "unplanned"


def capture(
    c: sqlite3.Connection,
    text: str,
    *,
    source: str | None = None,
    base: date | None = None,
    priority: str | None = None,
    extra_tags: str = "",
    due: str | None = None,
    description: str = "",
) -> int:
    base = base or today()
    cap = parse_capture(text, base)
    if cap.repeat:
        from . import recurring
        recurring.parse_rule(cap.repeat)          # a typo fails here, before anything is saved
    if due:
        d = parse_day(due, base)
        if not d:
            raise ValueError(f"Can't understand due date '{due}'")
        cap.due_date = d.isoformat()
    plan = cap.plan_date or base.isoformat()
    if source is None:
        source = "planned" if plan > today().isoformat() else default_source(c)
    tid = add_task(
        c,
        cap.title,
        description=description,
        priority=priority or cap.priority,
        tags=f"{cap.tags},{extra_tags}",
        source=source,
        plan_date=plan,
        due_date=cap.due_date,
        remind_at=cap.remind_at,
        pinned=cap.pinned,
    )
    if cap.waiting:  # details (what / who / trigger) can be filled in from the ⏳ panel
        add_confirmation(c, tid, blocking=cap.waiting == "block")
    if cap.repeat:
        from . import recurring
        recurring.set_repeat(c, tid, cap.repeat)
    return tid


# --------------------------------------------------------------------------- CRUD

def _event(c, task_id: int, kind: str, from_date: str | None = None, to_date: str | None = None):
    c.execute(
        "INSERT INTO task_events(task_id, at, kind, from_date, to_date) VALUES (?,?,?,?,?)",
        (task_id, now_str(), kind, from_date, to_date),
    )


def add_task(
    c: sqlite3.Connection,
    title: str,
    *,
    description: str = "",
    priority: str = "medium",
    tags: str = "",
    source: str = "planned",
    plan_date: str | None = None,
    due_date: str | None = None,
    remind_at: str | None = None,
    pinned: bool = False,
) -> int:
    title = title.strip()
    if not title:
        raise ValueError("Task title is empty")
    if priority not in PRIORITIES:
        raise ValueError(f"Priority must be one of {PRIORITIES}")
    if source not in SOURCES:
        raise ValueError(f"Source must be one of {SOURCES}")
    plan = plan_date or today().isoformat()
    ts = now_str()
    cur = c.execute(
        """INSERT INTO tasks(user_id, title, description, priority, tags, source, plan_date, original_date,
                             due_date, remind_at, pinned, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (uid(c), title, description.strip(), priority, normalize_tags(tags), source, plan, plan,
         due_date or None, remind_at or None, int(pinned), ts, ts),
    )
    _event(c, cur.lastrowid, "created", None, plan)
    return cur.lastrowid


def get_task(c: sqlite3.Connection, task_id: int) -> dict | None:
    r = c.execute(f"SELECT * FROM tasks WHERE id = ? AND {mine(c)}", (task_id,)).fetchone()
    return dict(r) if r else None


def _require(c, task_id: int) -> dict:
    t = get_task(c, task_id)
    if not t:
        raise LookupError(f"Task #{task_id} not found")
    return t


EDITABLE = ("title", "description", "priority", "status", "source", "tags",
            "plan_date", "due_date", "remind_at", "remind_note", "pinned", "next_step")


def update_task(c: sqlite3.Connection, task_id: int, **fields) -> None:
    """Validate everything first, then write — so a bad field never leaves a half-saved task."""
    t = _require(c, task_id)
    changes: dict = {}
    for k, v in fields.items():
        if k not in EDITABLE:
            raise ValueError(f"Field '{k}' is not editable")
        if isinstance(v, str):
            v = v.strip()
        if k in ("due_date", "remind_at") and not v:
            v = None
        if k == "next_step" and v is None:
            v = ""
        if k == "remind_note":
            v = (v or "")[:300] or None
        if k == "title" and not v:
            raise ValueError("Task title is empty")
        if k == "priority" and v not in PRIORITIES:
            raise ValueError(f"Priority must be one of {PRIORITIES}")
        if k == "status" and v not in STATUSES:
            raise ValueError(f"Status must be one of {STATUSES}")
        if k == "source" and v not in SOURCES:
            raise ValueError(f"Source must be one of {SOURCES}")
        if k == "tags":
            v = normalize_tags(v)
        if k == "pinned":
            v = 1 if v in (True, 1, "1", "on", "true") else 0
        if k in ("plan_date", "due_date") and v:
            date.fromisoformat(v)  # raises ValueError if malformed
        if k == "remind_at" and v:
            v = v.replace("T", " ")[:16]
            datetime.strptime(v, "%Y-%m-%d %H:%M")
        if t[k] != v:
            changes[k] = v
    if not changes:
        return

    new_plan = changes.pop("plan_date", None)
    if "status" in changes:
        changes["completed_at"] = now_str() if changes["status"] == "done" else None
        if changes["status"] == "waiting" and t["status"] != "waiting":
            raise ValueError("A task is blocked by adding a blocking confirmation (⏳ Waiting on…), not by status")
        if t["status"] == "waiting" and changes["status"] != "waiting":
            # unblocked by hand: keep tracking the confirmations, but they no longer block the task
            c.execute("UPDATE confirmations SET blocking = 0 WHERE task_id = ? AND status = 'open'", (task_id,))
        if t["status"] == "on_hold" and changes["status"] in OPEN_STATUSES and not new_plan \
                and t["plan_date"] < today().isoformat():
            # resumed: back on today's plan (not "pending from earlier"); not counted as a carry-forward
            changes["plan_date"] = today().isoformat()
            _event(c, task_id, "resumed", t["plan_date"], changes["plan_date"])
    if "remind_at" in changes:
        changes["reminded_at"] = None
    if changes:
        changes["updated_at"] = now_str()
        cols = ", ".join(f"{k} = ?" for k in changes)
        c.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*changes.values(), task_id))
        if "status" in changes:
            _event(c, task_id, changes["status"])
            if changes["status"] in ("done", "dropped", "on_hold"):
                from . import timetrack
                timetrack.stop(c, task_id)              # finishing or pausing a task stops its timer
        if "pinned" in changes:
            _event(c, task_id, "pinned" if changes["pinned"] else "unpinned")
    if new_plan:
        move_task(c, task_id, new_plan)


def set_status(c: sqlite3.Connection, task_id: int, status: str) -> None:
    update_task(c, task_id, status=status)


def set_pinned(c: sqlite3.Connection, task_id: int, pinned: bool) -> None:
    update_task(c, task_id, pinned=pinned)


def set_reminder(c: sqlite3.Connection, task_id: int, when: str, now: datetime | None = None,
                 note: str | None = None) -> str | None:
    """Set (or clear, with 'none') a task's reminder, optionally with a note saying what to do at that time
    (e.g. "Send the UAT report to Radhe"). Returns the stored 'YYYY-MM-DD HH:MM' or None."""
    at = parse_remind(when, now)
    if at:
        fields = {"remind_at": at} if note is None else {"remind_at": at, "remind_note": note}
        if note is not None and _require(c, task_id)["remind_at"] == at:
            c.execute("UPDATE tasks SET reminded_at = NULL WHERE id = ?", (task_id,))   # same time, new note: re-arm
        update_task(c, task_id, **fields)
    else:
        update_task(c, task_id, remind_at="", remind_note="")
    return at


# --------------------------------------------------------------------------- confirmations (waiting on others)
#
# A confirmation = "something this task is waiting for someone else to confirm". A task can have several.
#   blocking = 0  work continues; the confirmation is just tracked (task keeps its status and its day)
#   blocking = 1  the task can't move until it's confirmed → task status 'waiting' (shown as Blocked)
# The task's status follows its blocking confirmations (_sync_blocked).

def _follow_up(value: str | None) -> str | None:
    """'' → None; otherwise any parse_day() form ('fri', '+7', '2026-12-24')."""
    if not value or not value.strip():
        return None
    d = parse_day(value)
    if not d:
        raise ValueError(f"Can't understand follow-up date '{value}'")
    return d.isoformat()


def _note(c: sqlite3.Connection, task_id: int, text: str) -> None:
    """Timeline entry that does NOT change the task's status (unlike add_update)."""
    c.execute("INSERT INTO task_updates(task_id, at, text) VALUES (?,?,?)", (task_id, now_str(), text))


def get_confirmation(c: sqlite3.Connection, cid: int) -> dict:
    r = c.execute(f"SELECT * FROM confirmations WHERE id = ? AND task_id IN (SELECT id FROM tasks WHERE {mine(c)})",
                  (cid,)).fetchone()
    if not r:
        raise LookupError(f"Confirmation {cid} not found")
    return dict(r)


def _require_open(c, cid: int) -> dict:
    cf = get_confirmation(c, cid)
    if cf["status"] != "open":
        raise ValueError(f"That confirmation is already {cf['status']}")
    return cf


def _sync_blocked(c: sqlite3.Connection, task_id: int, day: date | None = None) -> None:
    """Blocked while any open blocking confirmation exists; when the last one clears, the task comes back
    to today's plan, in progress."""
    t = _require(c, task_id)
    n = c.execute("SELECT COUNT(*) FROM confirmations WHERE task_id = ? AND status = 'open' AND blocking = 1",
                  (task_id,)).fetchone()[0]
    if n and t["status"] in OPEN_STATUSES:
        c.execute("UPDATE tasks SET status = 'waiting', updated_at = ? WHERE id = ?", (now_str(), task_id))
        _event(c, task_id, "waiting")
    elif not n and t["status"] == "waiting":
        d = (day or today()).isoformat()
        c.execute("UPDATE tasks SET status = 'in_progress', plan_date = ?, updated_at = ? WHERE id = ?",
                  (d, now_str(), task_id))
        _event(c, task_id, "unblocked", t["plan_date"], d)


def _describe(what: str, waiting_on: str = "", trigger: str = "") -> str:
    out = what.strip() or "confirmation"
    if waiting_on.strip():
        out += f" — on {waiting_on.strip()}"
    if trigger.strip():
        out += f" ({trigger.strip()})"
    return out


def add_confirmation(c: sqlite3.Connection, task_id: int, what: str = "", *, waiting_on: str = "",
                     trigger: str = "", follow_up: str | None = None, blocking: bool = False) -> int:
    t = _require(c, task_id)
    if t["status"] in ("done", "dropped"):
        raise ValueError(f"Task #{task_id} is {t['status']}; reopen it first")
    cur = c.execute(
        "INSERT INTO confirmations(task_id, what, waiting_on, trigger_condition, follow_up_date, blocking, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (task_id, what.strip(), waiting_on.strip(), trigger.strip(), _follow_up(follow_up), int(blocking), now_str()))
    _note(c, task_id, f"⏳ Awaiting: {_describe(what, waiting_on, trigger)}" + (" · task blocked" if blocking else ""))
    _sync_blocked(c, task_id)
    return cur.lastrowid


def update_confirmation(c: sqlite3.Connection, cid: int, *, what: str | None = None, waiting_on: str | None = None,
                        trigger: str | None = None, follow_up: str | None = None,
                        blocking: bool | None = None) -> None:
    cf = _require_open(c, cid)
    sets = {}
    if what is not None:
        sets["what"] = what.strip()
    if waiting_on is not None:
        sets["waiting_on"] = waiting_on.strip()
    if trigger is not None:
        sets["trigger_condition"] = trigger.strip()
    if follow_up is not None:
        sets["follow_up_date"] = _follow_up(follow_up)
    if blocking is not None:
        sets["blocking"] = int(blocking)
    if sets:
        c.execute(f"UPDATE confirmations SET {', '.join(k + ' = ?' for k in sets)} WHERE id = ?", (*sets.values(), cid))
    _sync_blocked(c, cf["task_id"])


def resolve_confirmation(c: sqlite3.Connection, cid: int, answer: str = "", day: date | None = None) -> None:
    """It's confirmed. If that was the last thing blocking the task, the task is back on today, in progress."""
    cf = _require_open(c, cid)
    answer = answer.strip()
    c.execute("UPDATE confirmations SET status = 'confirmed', answer = ?, resolved_at = ? WHERE id = ?",
              (answer, now_str(), cid))
    _note(c, cf["task_id"], f"✅ Confirmed: {cf['what'] or 'confirmation received'}" + (f" → {answer}" if answer else ""))
    _sync_blocked(c, cf["task_id"], day)


def partial_confirmation(c: sqlite3.Connection, cid: int, note: str, remaining: str | None = None,
                         follow_up: str | None = None) -> None:
    """Part of it is confirmed: log it, optionally narrow down what's still awaited. Stays open."""
    cf = _require_open(c, cid)
    note = note.strip()
    if not note:
        raise ValueError("Write what was confirmed")
    narrowed = remaining.strip() if remaining and remaining.strip() and remaining.strip() != cf["what"] else None
    if narrowed:
        c.execute("UPDATE confirmations SET what = ? WHERE id = ?", (narrowed, cid))
    if follow_up is not None:
        c.execute("UPDATE confirmations SET follow_up_date = ? WHERE id = ?", (_follow_up(follow_up), cid))
    _note(c, cf["task_id"], f"◐ Partly confirmed: {note}" + (f" — still waiting for: {narrowed}" if narrowed else ""))


def delete_confirmation(c: sqlite3.Connection, cid: int) -> int:
    """Added by mistake: remove it completely, including its "⏳ Awaiting: …" timeline entry.
    (Use cancel_confirmation when it was real but is no longer needed — that keeps the history.)
    Files attached to it stay on the task."""
    cf = get_confirmation(c, cid)
    note = f"⏳ Awaiting: {_describe(cf['what'], cf['waiting_on'], cf['trigger_condition'])}"
    c.execute("DELETE FROM task_updates WHERE task_id = ? AND (text = ? OR text = ?) "
              "AND at BETWEEN ? AND datetime(?, '+5 seconds')",
              (cf["task_id"], note, note + " · task blocked", cf["created_at"], cf["created_at"]))
    c.execute("DELETE FROM confirmations WHERE id = ?", (cid,))
    _sync_blocked(c, cf["task_id"])
    return cf["task_id"]


def cancel_confirmation(c: sqlite3.Connection, cid: int) -> None:
    """No longer needed (e.g. the plan changed)."""
    cf = _require_open(c, cid)
    c.execute("UPDATE confirmations SET status = 'cancelled', resolved_at = ? WHERE id = ?", (now_str(), cid))
    _note(c, cf["task_id"], f"✕ No longer waiting for: {cf['what'] or 'confirmation'}")
    _sync_blocked(c, cf["task_id"])


def task_confirmations(c: sqlite3.Connection, task_id: int) -> list[dict]:
    """All confirmations of one task: open first, then resolved (newest first)."""
    return rows(c, "SELECT * FROM confirmations WHERE task_id = ? "
                   "ORDER BY status = 'open' DESC, COALESCE(resolved_at, created_at) DESC", (task_id,))


def attach_confirmations(c: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """t['confirms'] = the task's OPEN confirmations (shown under the task in every list)."""
    ids = list({t["id"] for t in items})
    by_task: dict[int, list[dict]] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in c.execute(f"SELECT * FROM confirmations WHERE status = 'open' AND task_id IN ({marks}) "
                           "ORDER BY blocking DESC, id", ids):
            by_task.setdefault(r["task_id"], []).append(dict(r))
    for t in items:
        t["confirms"] = by_task.get(t["id"], [])
    return items


def open_confirmations(c: sqlite3.Connection, day: date | None = None) -> list[dict]:
    """Every open confirmation on a live task, most urgent first: follow-up due → quiet → blocking → priority →
    oldest. Adds the task's title/priority/status, waiting_days, idle_days, followup_due, stale, last update."""
    d = day or today()
    try:
        stale_after = int(get_settings(c).get("waiting_stale_days", "14"))
    except ValueError:
        stale_after = 14
    items = rows(c, f"""
        SELECT cf.*, t.title, t.priority, t.status AS task_status, t.plan_date, t.pinned, t.due_date,
               (SELECT text FROM task_updates u WHERE u.task_id = t.id ORDER BY u.id DESC LIMIT 1) AS last_update,
               (SELECT at   FROM task_updates u WHERE u.task_id = t.id ORDER BY u.id DESC LIMIT 1) AS last_update_at,
               (SELECT COUNT(*) FROM task_updates u WHERE u.task_id = t.id) AS update_count
        FROM confirmations cf JOIN tasks t ON t.id = cf.task_id
        WHERE cf.status = 'open' AND {mine(c, 't')} AND t.status IN ('pending','in_progress','waiting','on_hold')""")
    for x in items:
        last = max(filter(None, [x["created_at"], x["last_update_at"]]))
        x["waiting_days"] = (d - date.fromisoformat(x["created_at"][:10])).days
        x["idle_days"] = (d - date.fromisoformat(last[:10])).days
        x["followup_due"] = bool(x["follow_up_date"] and x["follow_up_date"] <= d.isoformat())
        scheduled = bool(x["follow_up_date"] and x["follow_up_date"] > d.isoformat())
        x["stale"] = x["idle_days"] >= stale_after and not scheduled
    prio = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda x: (not x["followup_due"], not x["stale"], not x["blocking"], prio[x["priority"]],
                              x["created_at"]))
    return items


def waited(days: int) -> str:
    """0 → 'since today', 1 → '1 day', n → 'n days'."""
    return "since today" if days <= 0 else ("1 day" if days == 1 else f"{days} days")


def waiting_on_options(c: sqlite3.Connection) -> list[str]:
    """Previously used 'waiting on' values, most recent first (for autocomplete)."""
    return [r[0] for r in c.execute(
        f"SELECT waiting_on FROM confirmations cf JOIN tasks t ON t.id = cf.task_id "
        f"WHERE waiting_on != '' AND {mine(c, 't')} GROUP BY waiting_on "
        "ORDER BY MAX(cf.created_at) DESC LIMIT 30")]


def move_task(c: sqlite3.Connection, task_id: int, new_date: str, day: date | None = None) -> None:
    """Put a task on another day. Moving it *later* counts as one carry-forward."""
    t = _require(c, task_id)
    date.fromisoformat(new_date)
    if new_date == t["plan_date"]:
        return
    kind = "rolled" if new_date == (day or today()).isoformat() else "rescheduled"
    c.execute(
        "UPDATE tasks SET plan_date = ?, carry_count = carry_count + ?, updated_at = ? WHERE id = ?",
        (new_date, 1 if new_date > t["plan_date"] else 0, now_str(), task_id),
    )
    _event(c, task_id, kind, t["plan_date"], new_date)


def roll_to_today(c: sqlite3.Connection, task_id: int, day: date | None = None) -> None:
    move_task(c, task_id, (day or today()).isoformat(), day)


def roll_all(c: sqlite3.Connection, day: date | None = None) -> int:
    """Bring every open task from earlier days onto `day`. Returns how many moved."""
    d = (day or today()).isoformat()
    ids = [r["id"] for r in c.execute(
        f"SELECT id FROM tasks WHERE {mine(c)} AND {OPEN_SQL} AND plan_date < ? AND pinned = 0", (d,))]
    for i in ids:
        move_task(c, i, d, day)
    return len(ids)


_PRIO_RANK = {"low": 0, "medium": 1, "high": 2}
_STATUS_RANK = {"done": 0, "dropped": 0, "on_hold": 1, "pending": 1, "in_progress": 2, "waiting": 3}


def merge_tasks(c: sqlite3.Connection, keep_id: int, other_id: int, title: str | None = None) -> int:
    """Merge task `other_id` into `keep_id` and delete `other_id`.

    Moves updates, confirmations, documents (files too), milestones (appended) and history. The kept task
    takes the higher priority, the more active status, the earlier due date, both tags and descriptions,
    stays pinned if either was, and gets a timeline note. Returns keep_id."""
    if keep_id == other_id:
        raise ValueError("Pick two different tasks to merge")
    keep, other = _require(c, keep_id), _require(c, other_id)
    tags = ",".join(dict.fromkeys(x for x in (keep["tags"] + "," + other["tags"]).split(",") if x))
    desc = "\n\n".join(d for d in (keep["description"], other["description"]) if d and d.strip())
    dues = [d for d in (keep["due_date"], other["due_date"]) if d]
    reminds = [r for r, sent in ((keep["remind_at"], keep["reminded_at"]), (other["remind_at"], other["reminded_at"]))
               if r and not sent]
    status = max((keep["status"], other["status"]), key=lambda x: _STATUS_RANK.get(x, 1))
    if status in ("done", "dropped") and "pending" in (keep["status"], other["status"]):
        status = "pending"
    c.execute(
        "UPDATE tasks SET title = ?, priority = ?, status = ?, tags = ?, description = ?, due_date = ?, "
        "pinned = ?, carry_count = ?, original_date = ?, next_step = ?, remind_at = ?, reminded_at = ?, "
        "updated_at = ? WHERE id = ?",
        ((title or keep["title"]).strip(), max((keep["priority"], other["priority"]), key=lambda x: _PRIO_RANK.get(x, 1)),
         status, tags, desc, min(dues) if dues else None, int(bool(keep["pinned"] or other["pinned"])),
         max(keep["carry_count"], other["carry_count"]), min(keep["original_date"], other["original_date"]),
         keep["next_step"] or other["next_step"], min(reminds) if reminds else None, None if reminds else keep["reminded_at"],
         now_str(), keep_id))
    for table in ("task_updates", "confirmations", "task_events", "time_entries"):
        c.execute(f"UPDATE {table} SET task_id = ? WHERE task_id = ?", (keep_id, other_id))
    if not keep.get("recurrence_id") and other.get("recurrence_id"):       # keep repeating if either did
        c.execute("UPDATE tasks SET recurrence_id = ? WHERE id = ?", (other["recurrence_id"], keep_id))
    if c.execute("SELECT COUNT(*) FROM time_entries WHERE task_id = ? AND ended_at IS NULL", (keep_id,)).fetchone()[0] > 1:
        c.execute("UPDATE time_entries SET ended_at = ?, minutes = MAX(1, CAST(ROUND((julianday(?) - julianday(started_at)) * 1440) AS INTEGER)) "
                  "WHERE task_id = ? AND ended_at IS NULL", (now_str(), now_str(), keep_id))
    # milestones: append after the kept task's own
    start = c.execute("SELECT COALESCE(MAX(position), 0) FROM milestones WHERE task_id = ?", (keep_id,)).fetchone()[0]
    c.execute("UPDATE milestones SET task_id = ?, position = position + ? WHERE task_id = ?", (keep_id, start, other_id))
    c.execute("UPDATE attachments SET task_id = ? WHERE task_id = ?", (keep_id, other_id))
    _note(c, keep_id, f"🔀 Merged task #{other_id} “{other['title']}” into this task")
    _event(c, keep_id, "merged")
    c.execute("DELETE FROM tasks WHERE id = ?", (other_id,))
    if status == "waiting" or keep["status"] == "waiting" or other["status"] == "waiting":
        _sync_blocked(c, keep_id)
    # last: move the documents' files on disk (one folder per task)
    from . import attachments
    src, dst = attachments.root() / str(other_id), attachments.root() / str(keep_id)
    if src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        for f in src.iterdir():
            f.rename(dst / f.name)
        src.rmdir()
    return keep_id


def delete_task(c: sqlite3.Connection, task_id: int) -> None:
    from . import attachments
    _require(c, task_id)
    c.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    attachments.delete_task_files(task_id)


def task_events(c: sqlite3.Connection, task_id: int) -> list[dict]:
    return rows(c, "SELECT * FROM task_events WHERE task_id = ? ORDER BY id", (task_id,))


# --------------------------------------------------------------------------- progress updates

def add_update(c: sqlite3.Connection, task_id: int, text: str) -> int:
    """Log a progress update. Updating a pending task marks it in progress."""
    t = _require(c, task_id)
    text = text.strip()
    if not text:
        raise ValueError("Update text is empty")
    cur = c.execute("INSERT INTO task_updates(task_id, at, text) VALUES (?,?,?)", (task_id, now_str(), text))
    if t["status"] == "pending":
        update_task(c, task_id, status="in_progress")
    else:
        c.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now_str(), task_id))
    return cur.lastrowid


def get_updates(c: sqlite3.Connection, task_id: int) -> list[dict]:
    """All updates for a task, newest first."""
    return rows(c, f"SELECT * FROM task_updates WHERE task_id = ? AND task_id IN (SELECT id FROM tasks WHERE {mine(c)}) "
                   "ORDER BY id DESC", (task_id,))


def delete_update(c: sqlite3.Connection, update_id: int) -> int:
    r = c.execute(f"SELECT task_id FROM task_updates WHERE id = ? AND task_id IN (SELECT id FROM tasks WHERE {mine(c)})",
                  (update_id,)).fetchone()
    if not r:
        raise LookupError(f"Update {update_id} not found")
    c.execute("DELETE FROM task_updates WHERE id = ?", (update_id,))
    return r["task_id"]


def pin_update(c: sqlite3.Connection, update_id: int, pinned: bool | None = None) -> int:
    """Pin (or unpin; default toggles) an update so it always shows under the task. Returns task id."""
    r = c.execute(f"SELECT task_id, pinned FROM task_updates WHERE id = ? "
                  f"AND task_id IN (SELECT id FROM tasks WHERE {mine(c)})", (update_id,)).fetchone()
    if not r:
        raise LookupError(f"Update {update_id} not found")
    new = (not r["pinned"]) if pinned is None else pinned
    c.execute("UPDATE task_updates SET pinned = ? WHERE id = ?", (int(new), update_id))
    return r["task_id"]


def _is_milestone_note(text: str) -> bool:
    return text.startswith(("🏁 Milestone", "↺ Milestone"))


def attach_updates(c: sqlite3.Connection, items: list[dict], shown: int | None = None) -> list[dict]:
    """Add progress updates to each task dict (one query for the whole list).

    updates: all, newest first · pinned_updates: pinned ones (always shown) ·
    recent_updates: the newest `shown` of the rest · older_updates: the rest ·
    last_update / last_update_at / update_count for convenience.
    """
    s = get_settings(c)
    if shown is None:
        try:
            shown = max(1, int(s.get("updates_shown", "3")))
        except ValueError:
            shown = 3
    try:
        step = max(1, int(s.get("updates_more", "5")))
    except ValueError:
        step = 5
    ids = list({t["id"] for t in items})
    by_task: dict[int, list[dict]] = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for r in c.execute(f"SELECT * FROM task_updates WHERE task_id IN ({marks}) ORDER BY id DESC", ids):
            by_task.setdefault(r["task_id"], []).append(dict(r))
    for t in items:
        ups = by_task.get(t["id"], [])
        t["updates"] = ups
        # milestone ticks are shown by the milestone bar; keep them out of the short list under the task
        rest = [u for u in ups if not u["pinned"] and not _is_milestone_note(u["text"])]
        t["pinned_updates"] = [u for u in ups if u["pinned"]]
        t["recent_updates"] = rest[:shown]
        t["older_updates"] = rest[shown:]
        t["older_step"] = step                  # "Show more" reveals this many at a time
        t["update_count"] = len(ups)
        t["last_update"] = ups[0]["text"] if ups else None
        t["last_update_at"] = ups[0]["at"] if ups else None
    return items


# --------------------------------------------------------------------------- diary notes

def get_notes(c: sqlite3.Connection, d: str) -> str:
    r = c.execute(f"SELECT notes FROM day_entries WHERE date = ? AND {mine(c)}", (d,)).fetchone()
    return r["notes"] if r else ""


def save_notes(c: sqlite3.Connection, d: str, notes: str) -> None:
    date.fromisoformat(d)
    c.execute(
        "INSERT INTO day_entries(user_id, date, notes, updated_at) VALUES (?,?,?,?) "
        "ON CONFLICT(user_id, date) DO UPDATE SET notes = excluded.notes, updated_at = excluded.updated_at",
        (uid(c), d, notes.rstrip(), now_str()),
    )


def append_note(c: sqlite3.Connection, d: str, text: str) -> None:
    existing = get_notes(c, d)
    line = f"{datetime.now():%H:%M} {text.strip()}"
    save_notes(c, d, f"{existing}\n{line}" if existing else line)


# --------------------------------------------------------------------------- day view

@dataclass
class DayView:
    day: date
    is_today: bool
    is_past: bool
    notes: str = ""
    pinned: list[dict] = field(default_factory=list)     # today only: all live pinned tasks (side panel)
    waiting: list[dict] = field(default_factory=list)    # today only: open confirmations (side panel)
    blocked: list[dict] = field(default_factory=list)    # today only: tasks blocked until confirmed
    on_hold: list[dict] = field(default_factory=list)    # today only: tasks paused on purpose
    overdue: list[dict] = field(default_factory=list)    # today only: open & due before today
    carried: list[dict] = field(default_factory=list)    # today only: open, from earlier days
    planned: list[dict] = field(default_factory=list)    # open tasks for this day (any status on past days)
    done: list[dict] = field(default_factory=list)       # completed on this day
    moved_out: list[dict] = field(default_factory=list)  # past days: moved to a later day
    came_up: list[dict] = field(default_factory=list)    # unplanned tasks captured this day
    upcoming: list[dict] = field(default_factory=list)   # today only: next 7 days

    @property
    def open_all(self) -> list[dict]:
        return self.overdue + self.carried + [t for t in self.planned if t["status"] in OPEN_STATUSES]


def day_view(c: sqlite3.Connection, day: date | None = None) -> DayView:
    t0 = today()
    day = day or t0
    d = day.isoformat()
    if day == t0:
        from . import recurring
        recurring.materialize(c, day)            # today's copies of repeating tasks
    v = DayView(day=day, is_today=day == t0, is_past=day < t0, notes=get_notes(c, d))

    M = mine(c)
    v.done = rows(c, f"SELECT * FROM tasks WHERE {M} AND status = 'done' AND substr(completed_at,1,10) = ? "
                     "ORDER BY completed_at", (d,))
    v.came_up = rows(c, f"SELECT * FROM tasks WHERE {M} AND source = 'unplanned' AND substr(created_at,1,10) = ? "
                        "ORDER BY id", (d,))

    if v.is_today:
        # Pinned = "keep it on my day": a pinned task always sits in Today's plan (never "pending from
        # earlier"), and is also listed compactly in the side panel.
        v.pinned = rows(c, f"SELECT * FROM tasks WHERE {M} AND status IN ('pending','in_progress','waiting','on_hold') AND pinned = 1 "
                           f"ORDER BY {ORDER_SQL}")
        v.waiting = open_confirmations(c, day)
        v.blocked = rows(c, f"SELECT * FROM tasks WHERE {M} AND status = 'waiting' ORDER BY {ORDER_SQL}")
        v.on_hold = rows(c, f"SELECT * FROM tasks WHERE {M} AND status = 'on_hold' ORDER BY updated_at DESC")
        v.overdue = rows(c, f"SELECT * FROM tasks WHERE {M} AND {OPEN_SQL} AND due_date < ? "
                            f"ORDER BY due_date, {ORDER_SQL}", (d,))
        v.carried = rows(c, f"SELECT * FROM tasks WHERE {M} AND {OPEN_SQL} AND pinned = 0 AND plan_date < ? "
                            f"AND (due_date IS NULL OR due_date >= ?) ORDER BY plan_date DESC, {ORDER_SQL}",
                         (d, d))
        v.planned = rows(c, f"SELECT * FROM tasks WHERE {M} AND {OPEN_SQL} "
                            f"AND (plan_date = ? OR pinned = 1) "
                            f"AND (due_date IS NULL OR due_date >= ?) ORDER BY pinned DESC, {ORDER_SQL}", (d, d))
        end = (day + timedelta(days=7)).isoformat()
        v.upcoming = rows(c, f"SELECT * FROM tasks WHERE {M} AND {OPEN_SQL} AND pinned = 0 AND plan_date > ? AND plan_date <= ? "
                             f"ORDER BY plan_date, {ORDER_SQL}", (d, end))
    elif not v.is_past:
        v.planned = rows(c, f"SELECT * FROM tasks WHERE {M} AND {OPEN_SQL} AND plan_date = ? ORDER BY {ORDER_SQL}", (d,))
    else:
        # Historical record: what's still sitting on that day (left open, dropped, or done later)…
        v.planned = rows(
            c,
            f"SELECT * FROM tasks WHERE {M} AND plan_date = ? "
            f"AND NOT (status = 'done' AND substr(completed_at,1,10) = ?) ORDER BY {ORDER_SQL}",
            (d, d),
        )
        # …and what was carried forward away from it.
        v.moved_out = rows(
            c,
            "SELECT t.*, e.to_date AS moved_to, MAX(e.id) AS _ev FROM task_events e "
            "JOIN tasks t ON t.id = e.task_id "
            f"WHERE {mine(c, 't')} AND e.from_date = ? AND e.kind IN ('rolled','rescheduled','unblocked','resumed') AND t.plan_date != ? "
            "GROUP BY t.id ORDER BY t.id",
            (d, d),
        )
    everything = (v.pinned + v.blocked + v.on_hold + v.overdue + v.carried + v.planned + v.done + v.moved_out + v.came_up
                  + v.upcoming)
    attach_confirmations(c, everything)
    attach_updates(c, v.pinned + v.blocked + v.on_hold + v.overdue + v.carried + v.planned + v.done + v.moved_out + v.came_up + v.upcoming)
    from . import attachments
    attachments.attach_files(c, everything, v.waiting)
    from . import milestones, recurring, timetrack
    milestones.attach(c, everything, day)
    recurring.attach(c, everything)
    timetrack.attach(c, everything)
    return v


def open_due_by(c: sqlite3.Connection, day: date) -> list[dict]:
    return attach_updates(c, rows(
        c, f"SELECT * FROM tasks WHERE {mine(c)} AND {OPEN_SQL} AND due_date <= ? ORDER BY due_date, {ORDER_SQL}",
        (day.isoformat(),)))


# --------------------------------------------------------------------------- search / history / stats

def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search(c: sqlite3.Connection, q: str, limit: int = 200) -> tuple[list[dict], list[dict]]:
    """'#tag' searches tags exactly; anything else matches title, description, tags and diary notes."""
    q = q.strip()
    if not q:
        return [], []
    if q.startswith("#") and len(q) > 1 and " " not in q:
        tag = q[1:].lower()
        found = rows(c, f"SELECT * FROM tasks WHERE {mine(c)} AND ',' || tags || ',' LIKE ? "
                        "ORDER BY plan_date DESC, id DESC LIMIT ?", (f"%,{tag},%", limit))
        return attach_updates(c, found), []
    like = _like(q)
    found = rows(
        c,
        f"SELECT * FROM tasks WHERE {mine(c)} AND (title LIKE :q ESCAPE '\\' OR description LIKE :q ESCAPE '\\' "
        "OR tags LIKE :q ESCAPE '\\' OR next_step LIKE :q ESCAPE '\\' "
        "OR id IN (SELECT task_id FROM confirmations WHERE what LIKE :q ESCAPE '\\' "
        "          OR waiting_on LIKE :q ESCAPE '\\' OR trigger_condition LIKE :q ESCAPE '\\' "
        "          OR answer LIKE :q ESCAPE '\\') "
        "OR id IN (SELECT task_id FROM task_updates WHERE text LIKE :q ESCAPE '\\') "
        "OR id IN (SELECT task_id FROM milestones WHERE title LIKE :q ESCAPE '\\')) "
        "ORDER BY plan_date DESC, id DESC LIMIT :n",
        {"q": like, "n": limit},
    )
    attach_updates(c, found)
    notes = rows(c, f"SELECT date, notes FROM day_entries WHERE {mine(c)} AND notes LIKE ? ESCAPE '\\' "
                    "ORDER BY date DESC LIMIT ?", (like, limit))
    return found, notes


def history(c: sqlite3.Connection, limit: int = 90) -> list[dict]:
    M = mine(c)
    return rows(
        c,
        f"""
        WITH days AS (
          SELECT plan_date AS d FROM tasks WHERE {M} AND plan_date <= :t
          UNION SELECT substr(completed_at,1,10) FROM tasks WHERE {M} AND completed_at IS NOT NULL
          UNION SELECT substr(created_at,1,10) FROM tasks WHERE {M}
          UNION SELECT date FROM day_entries WHERE {M} AND notes != ''
        )
        SELECT d,
          (SELECT COUNT(*) FROM tasks WHERE {M} AND status='done' AND substr(completed_at,1,10)=d) AS done,
          (SELECT COUNT(*) FROM tasks WHERE {M} AND substr(created_at,1,10)=d) AS added,
          (SELECT COUNT(*) FROM tasks WHERE {M} AND source='unplanned' AND substr(created_at,1,10)=d) AS came_up,
          (SELECT COUNT(*) FROM tasks WHERE {M} AND plan_date=d AND status IN ('pending','in_progress')) AS left_open,
          (SELECT substr(notes,1,140) FROM day_entries WHERE {M} AND date=d) AS note
        FROM days WHERE d IS NOT NULL ORDER BY d DESC LIMIT :n
        """,
        {"t": today().isoformat(), "n": limit},
    )


def period_bounds(period: str, anchor: date) -> tuple[date, date]:
    if period == "month":
        start = anchor.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt - timedelta(days=1)
    start = anchor - timedelta(days=anchor.weekday())
    return start, start + timedelta(days=6)


def stats(c: sqlite3.Connection, start: date, end: date) -> dict:
    s, e = start.isoformat(), end.isoformat()
    M = mine(c)
    per_day = []
    d = start
    while d <= end:
        iso = d.isoformat()
        r = c.execute(
            f"""SELECT
                 (SELECT COUNT(*) FROM tasks WHERE {M} AND status='done' AND substr(completed_at,1,10)=?) AS done,
                 (SELECT COUNT(*) FROM tasks WHERE {M} AND substr(created_at,1,10)=?) AS added,
                 (SELECT COUNT(*) FROM tasks WHERE {M} AND source='unplanned' AND substr(created_at,1,10)=?) AS came_up,
                 (SELECT COUNT(*) FROM tasks WHERE {M} AND plan_date=? AND status IN ('pending','in_progress')) AS left_open
            """, (iso, iso, iso, iso)).fetchone()
        per_day.append({"date": d, **dict(r)})
        d += timedelta(days=1)

    added = rows(c, f"SELECT status, source, tags FROM tasks WHERE {M} AND substr(created_at,1,10) BETWEEN ? AND ?", (s, e))
    done_rows = rows(c, f"SELECT tags FROM tasks WHERE {M} AND status='done' AND substr(completed_at,1,10) BETWEEN ? AND ?",
                     (s, e))
    dropped = c.execute(f"SELECT COUNT(DISTINCT task_id) FROM task_events WHERE kind='dropped' "
                        f"AND task_id IN (SELECT id FROM tasks WHERE {M}) "
                        "AND substr(at,1,10) BETWEEN ? AND ?", (s, e)).fetchone()[0]
    by_tag: dict[str, int] = {}
    for r in done_rows:
        for tag in filter(None, r["tags"].split(",")):
            by_tag[tag] = by_tag.get(tag, 0) + 1
    added_done = sum(1 for r in added if r["status"] == "done")
    waiting_now = c.execute(f"SELECT COUNT(*) FROM confirmations WHERE status = 'open' "
                            f"AND task_id IN (SELECT id FROM tasks WHERE {M})").fetchone()[0]
    confirmed = c.execute(f"SELECT COUNT(*) FROM confirmations WHERE status = 'confirmed' "
                          f"AND task_id IN (SELECT id FROM tasks WHERE {M}) "
                          "AND substr(resolved_at,1,10) BETWEEN ? AND ?", (s, e)).fetchone()[0]
    return {
        "start": start,
        "end": end,
        "per_day": per_day,
        "done": len(done_rows),
        "added": len(added),
        "came_up": sum(1 for r in added if r["source"] == "unplanned"),
        "still_open": sum(1 for r in added if r["status"] in OPEN_STATUSES),
        "dropped": dropped,
        "waiting_now": waiting_now,
        "confirmed": confirmed,
        "completion_rate": round(100 * added_done / len(added)) if added else None,
        "by_tag": sorted(by_tag.items(), key=lambda kv: (-kv[1], kv[0])),
        "max_bar": max([1] + [p["done"] + p["left_open"] for p in per_day]),
    }
