"""Status update: a ready-to-paste summary of a week (or month) for your manager or team.

Sections: done · milestones reached · in progress · waiting on others · coming up next. Built from the signed-in
user's own diary; plain text so it pastes cleanly into email, Teams or a doc.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from . import milestones, tasks
from .db import mine
from .digest import Message, Section


def _short(iso: str) -> str:
    return date.fromisoformat(iso[:10]).strftime("%a %d %b")


def _clip(text: str, n: int = 110) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _latest_note(t: dict) -> str:
    """Newest progress update that isn't an automatic milestone / merge / repeat note."""
    for u in t.get("updates", []):
        if not u["text"].startswith(("🏁", "↺", "🔀", "↻", "⏳", "📋", "✅ Confirmed")):
            return _clip(u["text"])
    return ""


def _ms_bit(t: dict) -> str:
    if not t.get("ms_total"):
        return ""
    bit = f"{t['ms_done']}/{t['ms_total']} milestones"
    cur = t.get("ms_current")
    if cur:
        bit += f", next: {cur['title']}" + (f" (target {_short(cur['target_date'])})" if cur.get("target_date") else "")
    return bit


def build(c: sqlite3.Connection, start: date, end: date) -> dict:
    s, e = start.isoformat(), end.isoformat()
    M = mine(c)
    done = tasks.rows(c, f"SELECT * FROM tasks WHERE {M} AND status = 'done' "
                         "AND substr(completed_at,1,10) BETWEEN ? AND ? ORDER BY completed_at", (s, e))
    reached = tasks.rows(c, f"SELECT m.title, m.done_at, t.title AS task_title FROM milestones m JOIN tasks t ON t.id = m.task_id "
                            f"WHERE {mine(c, 't')} AND m.done_at IS NOT NULL AND substr(m.done_at,1,10) BETWEEN ? AND ? "
                            "ORDER BY m.done_at", (s, e))
    # open work you actually touched in the period (or that is in progress)
    active = tasks.rows(c, f"SELECT * FROM tasks WHERE {M} AND status IN ('pending','in_progress','waiting','on_hold') AND ("
                           "status = 'in_progress' OR id IN (SELECT task_id FROM task_updates WHERE substr(at,1,10) BETWEEN ? AND ?)"
                           ") ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, plan_date", (s, e))
    nxt_s, nxt_e = (end + timedelta(days=1)).isoformat(), (end + timedelta(days=7)).isoformat()
    coming = tasks.rows(c, f"SELECT * FROM tasks WHERE {M} AND status IN ('pending','in_progress','waiting','on_hold') AND ("
                           "plan_date BETWEEN ? AND ? OR due_date BETWEEN ? AND ?) ORDER BY COALESCE(due_date, plan_date)",
                        (nxt_s, nxt_e, nxt_s, nxt_e))
    ms_next = tasks.rows(c, f"SELECT m.title, m.target_date, t.title AS task_title FROM milestones m JOIN tasks t ON t.id = m.task_id "
                            f"WHERE {mine(c, 't')} AND m.done_at IS NULL AND m.target_date BETWEEN ? AND ? "
                            "AND t.status IN ('pending','in_progress','waiting','on_hold') ORDER BY m.target_date", (nxt_s, nxt_e))
    waiting = tasks.open_confirmations(c, end)
    tasks.attach_updates(c, done + active)
    milestones.attach(c, active)
    from . import timetrack
    spent = timetrack.summary(c, start, end)
    mins = {x["id"]: x["minutes"] for x in spent["tasks"]}
    def tm(t):
        return f" [{timetrack.fmt(mins[t['id']])}]" if mins.get(t["id"]) else ""

    sections = []
    sections.append(("✅ Done", [t["title"] + tm(t) + (f" — {_latest_note(t)}" if _latest_note(t) else "") for t in done]))
    sections.append(("🏁 Milestones reached", [f"{m['task_title']}: {m['title']} ({_short(m['done_at'])})" for m in reached]))
    prog = []
    for t in active:
        bits = [b for b in (_ms_bit(t), _latest_note(t)) if b]
        prog.append(t["title"] + tm(t) + (" — " + " · ".join(bits) if bits else ""))
    sections.append(("🔄 In progress", prog))
    sections.append(("⏳ Waiting on others", [
        f"{w['title']}: {w['what'] or 'confirmation'}" + (f" (from {w['waiting_on']}" if w["waiting_on"] else " (")
        + f", {tasks.waited(w['waiting_days'])})" + (" · blocked" if w["blocking"] else "") for w in waiting]))
    upcoming = [f"{t['title']}" + (f" — due {_short(t['due_date'])}" if t["due_date"] and nxt_s <= t["due_date"] <= nxt_e
                                   else f" — {_short(t['plan_date'])}") for t in coming]
    upcoming += [f"{m['task_title']}: {m['title']} — target {_short(m['target_date'])}" for m in ms_next]
    sections.append(("📅 Coming up next", upcoming))

    period = f"{start:%d %b} – {end:%d %b %Y}" if start != end else f"{start:%d %b %Y}"
    title = f"Status update: {period}"
    lines = [title, ""]
    if spent["total"]:
        lines[1:1] = [f"Time tracked: {timetrack.fmt(spent['total'])}", ""]
        lines.pop()
    for head, items in sections:
        if not items:
            continue
        lines.append(f"{head} ({len(items)})")
        lines += [f"- {x}" for x in items]
        lines.append("")
    if len(lines) == 2:
        lines.append("Nothing recorded for this period.")
    return {"title": title, "sections": sections, "text": "\n".join(lines).rstrip() + "\n"}


def as_message(rep: dict) -> Message:
    counts = ", ".join(f"{len(items)} {head.split(' ', 1)[1].lower()}" for head, items in rep["sections"][:3] if items)
    return Message(kind="status", title=f"📝 {rep['title']}", summary=counts or "Nothing recorded for this period.",
                   sections=[Section(head, items, "—") for head, items in rep["sections"] if items])
