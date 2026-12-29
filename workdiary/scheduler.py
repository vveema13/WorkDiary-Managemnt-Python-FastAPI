"""Reminder jobs + APScheduler wiring.

Jobs run inside the web server process (`wd serve`), once per active user, each on that user's own schedule
and channels. Each job de-duplicates through reminder_log, so a restart, a catch-up run or a manual
"send now" never double-sends the scheduled digest for the same day.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import auth, digest, export, milestones, notify, recurring, tasks
from .db import get_db, get_settings, mine, uid

log = logging.getLogger("workdiary.scheduler")
GRACE = timedelta(hours=3)  # Mac asleep at 9:00 and woken at 10:30? Still send the morning digest.


# --------------------------------------------------------------------------- log / dedupe
# Every job works for one user at a time on a connection scoped to them (get_db(uid)); reminder_log rows
# carry user_id, so one person's digest never stops another's.

def already_sent(c, kind: str, ref: str) -> bool:
    return c.execute("SELECT 1 FROM reminder_log WHERE user_id = ? AND kind=? AND ref=? AND ok=1 LIMIT 1",
                     (uid(c), kind, ref)).fetchone() is not None


def log_send(c, kind: str, ref: str, results: dict) -> bool:
    ok = any(err is None for err in results.values())
    error = "; ".join(f"{ch}: {err}" for ch, err in results.items() if err) or (
        None if results else "no channels enabled")
    c.execute("INSERT INTO reminder_log(user_id, kind, ref, sent_at, channels, ok, error) VALUES (?,?,?,?,?,?,?)",
              (uid(c), kind, ref, tasks.now_str(), ",".join(results), int(ok), error))
    return ok


def is_workday(settings: dict, day: date) -> bool:
    return day.strftime("%a").lower()[:3] in settings["workdays"].split(",")


def _user_ids(user: int | None) -> list[int]:
    if user is not None:
        return [user]
    with get_db() as c:
        return [u["id"] for u in auth.active_users(c)]


def _each(user: int | None, fn) -> dict | None:
    """Run fn(uid) for one user or every active user; returns the last non-empty result."""
    out = None
    for u in _user_ids(user):
        try:
            r = fn(u)
        except Exception:  # one person's broken data must not stop everyone else's reminders
            log.exception("job failed for user %s", u)
            continue
        out = r if r is not None else out
    return out


# --------------------------------------------------------------------------- jobs

def _digest_one(u: int, kind: str, builder, force: bool, day: date) -> dict | None:
    ref = day.isoformat()
    with get_db(u) as c:
        if not force and already_sent(c, kind, ref):
            log.info("%s digest for %s already sent (user %s)", kind, ref, u)
            return None
        msg = builder(c, day)
        settings = get_settings(c)
    results = notify.send(msg, settings)
    with get_db(u) as c:
        log_send(c, kind, ref if not force else f"{ref}:manual", results)
    return results


def run_morning(force: bool = False, day: date | None = None, user: int | None = None):
    return _each(user, lambda u: _digest_one(u, "morning", digest.morning, force, day or tasks.today()))


def run_eod(force: bool = False, day: date | None = None, user: int | None = None):
    return _each(user, lambda u: _digest_one(u, "eod", digest.eod, force, day or tasks.today()))


def _due_one(u: int, force: bool, day: date) -> dict | None:
    d = day.isoformat()
    with get_db(u) as c:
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
    with get_db(u) as c:
        for m in fresh_ms:
            log_send(c, "milestone", f"m{m['id']}:{d}", results)
        for t in fresh:
            log_send(c, "due", f"{t['id']}:{d}", results)
        for t in fresh_follow:
            log_send(c, "followup", f"c{t['id']}:{d}", results)
    return results


def run_due_alerts(force: bool = False, day: date | None = None, user: int | None = None) -> dict | None:
    """One message per person: open tasks due today/overdue + follow-ups whose date has come + milestones
    in their warning window. Each item is alerted at most once per day."""
    return _each(user, lambda u: _due_one(u, force, day or tasks.today()))


def _reminders_one(u: int, now: datetime) -> int:
    with get_db(u) as c:
        due = tasks.rows(c, f"SELECT * FROM tasks WHERE {mine(c)} AND status IN ('pending','in_progress','waiting','on_hold') "
                            "AND remind_at IS NOT NULL "
                            "AND reminded_at IS NULL AND remind_at <= ?", (now.strftime("%Y-%m-%d %H:%M"),))
        for t in due:  # mark first: a failing channel must not re-fire every minute
            c.execute("UPDATE tasks SET reminded_at = ? WHERE id = ?", (tasks.now_str(), t["id"]))
        ms = milestones.due_reminders(c, now.strftime("%Y-%m-%d %H:%M"))
        for m in ms:
            c.execute("UPDATE milestones SET reminded_at = ? WHERE id = ?", (tasks.now_str(), m["id"]))
        settings = get_settings(c)
    for t in due:
        results = notify.send(digest.task_reminder(t), settings)
        with get_db(u) as c:
            log_send(c, "task", f"{t['id']}:{t['remind_at']}", results)
    for m in ms:
        results = notify.send(digest.milestone_reminder(m), settings)
        with get_db(u) as c:
            log_send(c, "milestone_reminder", f"m{m['id']}:{m['remind_at']}", results)
    return len(due) + len(ms)


def run_task_reminders(now: datetime | None = None, user: int | None = None) -> int:
    """Per-task and per-milestone 'remind me at' times, for everyone. Checked every minute."""
    now = now or datetime.now()
    total = 0
    for u in _user_ids(user):
        try:
            total += _reminders_one(u, now)
        except Exception:
            log.exception("reminders failed for user %s", u)
    return total


_tried: set[tuple[int, str, str]] = set()   # (user, job, day) attempted by this process


def run_schedules(now: datetime | None = None) -> None:
    """Every minute: for each person, run their morning / due-alert / end-of-day job if its time has come
    (within GRACE, so a sleeping laptop or a restart still sends). Each job also de-duplicates itself."""
    now = now or datetime.now()
    for u in _user_ids(None):
        with get_db(u) as c:
            s = get_settings(c)
            try:
                recurring.materialize(c, now.date())      # today's repeating tasks exist before any digest
            except Exception:
                log.exception("repeating tasks failed for user %s", u)
        if not is_workday(s, now.date()):
            continue
        for key, job, fn in (("morning_time", "morning", run_morning), ("due_alert_time", "due", run_due_alerts),
                             ("eod_time", "eod", run_eod)):
            try:
                at = datetime.combine(now.date(), time.fromisoformat(s[key]))
            except ValueError:
                continue
            mark = (u, job, now.date().isoformat())
            if at <= now <= at + GRACE and mark not in _tried:
                _tried.add(mark)
                log.info("running %s for user %s", job, u)
                fn(user=u)


catch_up = run_schedules   # on startup the same check sends anything missed in the last GRACE hours


def run_backup() -> None:
    path = export.backup_db()
    log.info("backup written to %s", path)


# --------------------------------------------------------------------------- scheduler

def apply_schedule(sched: BackgroundScheduler) -> None:
    """Jobs are per person and read their times each minute, so settings changes need no re-registration."""
    sched.add_job(run_schedules, IntervalTrigger(minutes=1), id="schedules", replace_existing=True)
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
