"""Reminder jobs + APScheduler wiring.

Jobs run inside the web server process (`wd serve`). Each job de-duplicates through reminder_log, so a
restart, a catch-up run or a manual "send now" never double-sends the scheduled digest for the same day.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import digest, export, milestones, notify, tasks
from .db import get_db, get_settings

log = logging.getLogger("workdiary.scheduler")
GRACE = timedelta(hours=3)  # Mac asleep at 9:00 and woken at 10:30? Still send the morning digest.


# --------------------------------------------------------------------------- log / dedupe

def already_sent(c, kind: str, ref: str) -> bool:
    return c.execute("SELECT 1 FROM reminder_log WHERE kind=? AND ref=? AND ok=1 LIMIT 1",
                     (kind, ref)).fetchone() is not None


def log_send(c, kind: str, ref: str, results: dict) -> bool:
    ok = any(err is None for err in results.values())
    error = "; ".join(f"{ch}: {err}" for ch, err in results.items() if err) or (
        None if results else "no channels enabled")
    c.execute("INSERT INTO reminder_log(kind, ref, sent_at, channels, ok, error) VALUES (?,?,?,?,?,?)",
              (kind, ref, tasks.now_str(), ",".join(results), int(ok), error))
    return ok


def is_workday(settings: dict, day: date) -> bool:
    return day.strftime("%a").lower()[:3] in settings["workdays"].split(",")


# --------------------------------------------------------------------------- jobs

def _digest_job(kind: str, builder, force: bool = False, day: date | None = None) -> dict | None:
    day = day or tasks.today()
    ref = day.isoformat()
    with get_db() as c:
        if not force and already_sent(c, kind, ref):
            log.info("%s digest for %s already sent", kind, ref)
            return None
        msg = builder(c, day)
        settings = get_settings(c)
    results = notify.send(msg, settings)
    with get_db() as c:
        log_send(c, kind, ref if not force else f"{ref}:manual", results)
    return results


def run_morning(force: bool = False, day: date | None = None):
    return _digest_job("morning", digest.morning, force, day)


def run_eod(force: bool = False, day: date | None = None):
    return _digest_job("eod", digest.eod, force, day)


def run_due_alerts(force: bool = False, day: date | None = None) -> dict | None:
    """One message: open tasks due today/overdue + waiting items whose follow-up date has come.

    Each task is alerted at most once per day (kind 'due' / 'followup'). A follow-up keeps nagging daily
    until you confirm it, set a new follow-up date, or clear it."""
    day = day or tasks.today()
    d = day.isoformat()
    with get_db() as c:
        items = tasks.open_due_by(c, day)
        fresh = [t for t in items if force or not already_sent(c, "due", f"{t['id']}:{d}")]
        follow = [t for t in tasks.open_confirmations(c, day) if t["followup_due"]]
        fresh_follow = [t for t in follow if force or not already_sent(c, "followup", f"c{t['id']}:{d}")]
        # milestones: daily from `warn_days` before the target until ticked done
        fresh_ms = [m for m in milestones.alerts(c, day) if force or not already_sent(c, "milestone", f"m{m['id']}:{d}")]
        settings = get_settings(c)
    if not fresh and not fresh_follow and not fresh_ms:
        return None
    results = notify.send(digest.due_alert(fresh, day, fresh_follow, fresh_ms), settings)
    with get_db() as c:
        for m in fresh_ms:
            log_send(c, "milestone", f"m{m['id']}:{d}", results)
        for t in fresh:
            log_send(c, "due", f"{t['id']}:{d}", results)
        for t in fresh_follow:
            log_send(c, "followup", f"c{t['id']}:{d}", results)
    return results


def run_task_reminders(now: datetime | None = None) -> int:
    """Per-task 'remind me at' times. Checked every minute."""
    now = now or datetime.now()
    with get_db() as c:
        due = tasks.rows(c, "SELECT * FROM tasks WHERE status IN ('pending','in_progress','waiting') "
                            "AND remind_at IS NOT NULL "
                            "AND reminded_at IS NULL AND remind_at <= ?", (now.strftime("%Y-%m-%d %H:%M"),))
        for t in due:  # mark first: a failing channel must not re-fire every minute
            c.execute("UPDATE tasks SET reminded_at = ? WHERE id = ?", (tasks.now_str(), t["id"]))
        settings = get_settings(c)
    for t in due:
        results = notify.send(digest.task_reminder(t), settings)
        with get_db() as c:
            log_send(c, "task", f"{t['id']}:{t['remind_at']}", results)
    # one-off milestone reminders
    with get_db() as c:
        ms = milestones.due_reminders(c, now.strftime("%Y-%m-%d %H:%M"))
        for m in ms:
            c.execute("UPDATE milestones SET reminded_at = ? WHERE id = ?", (tasks.now_str(), m["id"]))
    for m in ms:
        results = notify.send(digest.milestone_reminder(m), settings)
        with get_db() as c:
            log_send(c, "milestone_reminder", f"m{m['id']}:{m['remind_at']}", results)
    return len(due) + len(ms)


def run_backup() -> None:
    path = export.backup_db()
    log.info("backup written to %s", path)


def catch_up(now: datetime | None = None) -> None:
    """On startup: send today's digests whose time passed less than GRACE ago (e.g. after a reboot)."""
    now = now or datetime.now()
    with get_db() as c:
        settings = get_settings(c)
    if not is_workday(settings, now.date()):
        return
    for key, fn in (("morning_time", run_morning), ("due_alert_time", run_due_alerts), ("eod_time", run_eod)):
        at = datetime.combine(now.date(), time.fromisoformat(settings[key]))
        if at <= now <= at + GRACE:
            log.info("catch-up: running %s", fn.__name__)
            fn()


# --------------------------------------------------------------------------- scheduler

def apply_schedule(sched: BackgroundScheduler) -> None:
    """(Re)register jobs from current settings. Called at startup and whenever settings change."""
    with get_db() as c:
        s = get_settings(c)
    days = s["workdays"] or "mon-fri"
    for job_id, fn, key in (("morning", run_morning, "morning_time"),
                            ("eod", run_eod, "eod_time"),
                            ("due_alerts", run_due_alerts, "due_alert_time")):
        h, m = (int(x) for x in s[key].split(":"))
        sched.add_job(fn, CronTrigger(day_of_week=days, hour=h, minute=m), id=job_id, replace_existing=True)
    sched.add_job(run_task_reminders, IntervalTrigger(minutes=1), id="task_reminders", replace_existing=True)
    sched.add_job(run_backup, CronTrigger(hour=23, minute=30), id="nightly_backup", replace_existing=True)


def build_scheduler() -> BackgroundScheduler:
    sched = BackgroundScheduler(job_defaults={
        "coalesce": True,
        "max_instances": 1,
        "misfire_grace_time": int(GRACE.total_seconds()),
    })
    apply_schedule(sched)
    return sched


def next_runs(sched: BackgroundScheduler | None) -> list[tuple[str, datetime | None]]:
    if not sched:
        return []
    return [(j.id, j.next_run_time) for j in sorted(sched.get_jobs(), key=lambda j: j.id)]
