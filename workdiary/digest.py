"""Build notification *content* (channel-agnostic). notify.py renders it for email / Teams / macOS."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date

from . import config, tasks

PRIO_MARK = {"high": "🔴", "medium": "🟡", "low": "⚪"}


@dataclass
class Section:
    title: str
    lines: list[str]
    empty: str = ""


@dataclass
class Message:
    kind: str
    title: str
    summary: str
    sections: list[Section] = field(default_factory=list)
    link: str = config.BASE_URL


def _short(iso: str) -> str:
    return date.fromisoformat(iso[:10]).strftime("%a %d %b")


def task_line(t: dict, day: date | None = None, *, age: bool = False) -> str:
    bits = [f"{PRIO_MARK.get(t['priority'], '')} {'📌 ' if t.get('pinned') else ''}{t['title']}"]
    meta = []
    if t["status"] == "in_progress":
        meta.append("in progress")
    if t.get("due_date"):
        meta.append(f"due {_short(t['due_date'])}")
    if age and day:
        n = (day - date.fromisoformat(t["plan_date"])).days
        meta.append("from yesterday" if n == 1 else f"from {n} days ago")
    if t.get("tags"):
        meta.append(" ".join("#" + x for x in t["tags"].split(",")))
    if meta:
        bits.append("— " + " · ".join(meta))
    bits.append(f"[{t['id']}]")
    if t.get("last_update"):
        text = t["last_update"].replace("\n", " ")
        text = text if len(text) <= 140 else text[:137] + "…"
        bits.append(f"\n    💬 {_when(t['last_update_at'])}: {text}")
    return " ".join(bits)


def _when(ts: str) -> str:
    """'14:32' for today, 'Thu 17 Dec 14:32' otherwise."""
    d = date.fromisoformat(ts[:10])
    return ts[11:16] if d == tasks.today() else f"{d:%a %d %b} {ts[11:16]}"


def waiting_line(t: dict) -> str:
    """One open confirmation (from tasks.open_confirmations):
    '🔴 UBONA TO OZ :: SIP trunking [12] · BLOCKED
        confirm: which IVR selection goes to the BOT · on: Ubona · when: after UAT · 9d · FOLLOW-UP DUE'"""
    head = f"{PRIO_MARK.get(t['priority'], '')} {t['title']} [{t['task_id']}]" + (" · BLOCKED" if t["blocking"] else "")
    meta = []
    if t.get("what"):
        meta.append(f"confirm: {t['what']}")
    if t.get("waiting_on"):
        meta.append(f"on: {t['waiting_on']}")
    if t.get("trigger_condition"):
        meta.append(f"when: {t['trigger_condition']}")
    if "waiting_days" in t:
        meta.append(f"waiting {tasks.waited(t['waiting_days'])}")
    if t.get("followup_due"):
        meta.append("FOLLOW-UP DUE")
    elif t.get("follow_up_date"):
        meta.append(f"follow up {_short(t['follow_up_date'])}")
    if t.get("stale"):
        meta.append(f"no movement {t['idle_days']}d")
    return head + ("\n    " + " · ".join(meta) if meta else "")


def milestone_line(m: dict) -> str:
    from .milestones import left_text
    return (f"{PRIO_MARK.get(m['priority'], '')} 🏁 {m['title']} — {left_text(m['days_left'])} "
            f"(target {_short(m['target_date'])}) · {m['task_title']} [{m['task_id']}]")


def milestone_reminder(m: dict) -> Message:
    return Message(kind="milestone", title=f"🏁 {m['title']}",
                   summary=m.get("remind_note") or f"Milestone reminder for {m['task_title']}",
                   sections=[Section("Milestone", [f"🏁 {m['title']} · {m['task_title']} [{m['task_id']}]"
                                                   + (f" · target {_short(m['target_date'])}" if m.get("target_date") else "")])])


def _nonempty(sections: list[Section], keep: set[str]) -> list[Section]:
    return [s for s in sections if s.lines or s.title in keep]


def morning(c: sqlite3.Connection, day: date | None = None) -> Message:
    day = day or tasks.today()
    v = tasks.day_view(c, day)
    plan_title = "📋 Today's plan"
    sections = [
        Section("⚠️ Overdue", [task_line(t, day) for t in v.overdue]),
        Section("↩️ Pending from earlier days", [task_line(t, day, age=True) for t in v.carried]),
        Section(plan_title, [task_line(t, day) for t in v.planned],
                empty="Nothing planned yet — open the diary and plan your day."),
        Section("⛔ Blocked until confirmed", [task_line(t, day) for t in v.blocked]),
        Section("⏸ On hold", [task_line(t, day) for t in v.on_hold]),
        Section("⏳ Awaiting confirmation", [waiting_line(x) for x in v.waiting]),
        Section("🏁 Milestones due soon or late", [milestone_line(m) for m in _ms_alerts(c, day)]),
    ]
    return Message(
        kind="morning",
        title=f"Good morning — {day:%a %d %b}",
        summary=f"{len(v.planned)} planned · {len(v.carried)} carried over · {len(v.overdue)} overdue"
                + (f" · {len(v.blocked)} blocked" if v.blocked else "")
                + (f" · {len(v.waiting)} awaiting confirmation" if v.waiting else "")
                + (f" ({sum(t['followup_due'] for t in v.waiting)} follow-up due)"
                   if any(t["followup_due"] for t in v.waiting) else ""),
        sections=_nonempty(sections, {plan_title}),
    )


def eod(c: sqlite3.Connection, day: date | None = None) -> Message:
    day = day or tasks.today()
    v = tasks.day_view(c, day)
    open_all = v.open_all
    done_title = "✅ Done today"
    sections = [
        Section(done_title, [task_line(t) for t in v.done], empty="Nothing marked done today."),
        Section("⏳ Still open — will carry forward", [task_line(t, day) for t in open_all]),
        Section("⚡ Came up today", [task_line(t) for t in v.came_up]),
        Section("⛔ Still blocked", [task_line(t, day) for t in v.blocked]),
        Section("⏳ Still awaiting confirmation", [waiting_line(x) for x in v.waiting]),
        Section("📝 Diary notes", [ln for ln in v.notes.splitlines() if ln.strip()]),
    ]
    return Message(
        kind="eod",
        title=f"End of day — {day:%a %d %b}",
        summary=f"{len(v.done)} done · {len(open_all)} still open · {len(v.came_up)} came up today"
                + (f" · {len(v.waiting)} awaiting confirmation" if v.waiting else ""),
        sections=_nonempty(sections, {done_title}),
    )


def _ms_alerts(c, day):
    from . import milestones
    return milestones.alerts(c, day)


def due_alert(items: list[dict], day: date | None = None, followups: list[dict] | None = None,
              ms: list[dict] | None = None) -> Message:
    """Due/overdue tasks, waiting items whose follow-up date has arrived, and milestones near/past target."""
    day = day or tasks.today()
    d = day.isoformat()
    followups = followups or []
    ms = ms or []
    overdue = [t for t in items if t["due_date"] < d]
    due_today = [t for t in items if t["due_date"] == d]
    parts = []
    if items:
        parts.append(f"{len(due_today)} due today · {len(overdue)} overdue")
    if followups:
        parts.append(f"{len(followups)} confirmation(s) to chase")
    if ms:
        parts.append(f"{len(ms)} milestone(s) due soon or late")
    return Message(
        kind="due",
        title=f"⏰ {len(items) + len(followups) + len(ms)} item(s) need attention",
        summary=" · ".join(parts),
        sections=_nonempty([
            Section("Due today", [task_line(t) for t in due_today]),
            Section("Overdue", [task_line(t) for t in overdue]),
            Section("🔔 Follow up — still awaiting confirmation", [waiting_line(t) for t in followups]),
            Section("🏁 Milestones", [milestone_line(m) for m in ms]),
        ], set()),
    )


def task_reminder(t: dict) -> Message:
    """The note you wrote ("what to do now") leads; the task follows for context."""
    note = (t.get("remind_note") or "").strip()
    if note:
        return Message(kind="task", title=f"⏰ {note}", summary=f"Reminder for: {t['title']}",
                       sections=[Section("What to do", [note]), Section("Task", [task_line(t)])])
    summary = t["description"][:200] if t.get("description") else (
        f"Due {_short(t['due_date'])}" if t.get("due_date") else "Reminder")
    return Message(kind="task", title=f"⏰ {t['title']}", summary=summary,
                   sections=[Section("Task", [task_line(t)])])


def test_message() -> Message:
    return Message(kind="test", title="Work Diary test notification",
                   summary="If you can read this, the channel works. ✅",
                   sections=[Section("Example", ["🔴 Example high-priority task — due Fri 18 Dec · #demo [0]"])])
