"""On hold: a task paused on purpose. Off the daily plan (not carried, not overdue) until resumed."""
import sqlite3
from datetime import date, timedelta

from fastapi.testclient import TestClient

from workdiary import config, db, recurring, tasks, timetrack
from workdiary.web import app

from conftest import signed_in

TODAY = date.today()
LAST_WEEK = (TODAY - timedelta(days=6)).isoformat()


def test_hold_takes_task_off_the_plan_and_resume_brings_it_back(conn):
    tid = tasks.add_task(conn, "Vendor integration", plan_date=LAST_WEEK, due_date=LAST_WEEK)
    v = tasks.day_view(conn, TODAY)
    assert tid in [t["id"] for t in v.overdue]
    tasks.set_status(conn, tid, "on_hold")
    v = tasks.day_view(conn, TODAY)
    assert [t["id"] for t in v.on_hold] == [tid]
    assert tid not in [t["id"] for t in v.overdue + v.carried + v.planned + v.upcoming]
    assert tasks.roll_all(conn, TODAY) == 0                       # not carried forward while on hold
    tasks.set_status(conn, tid, "in_progress")                    # resume
    t = tasks.get_task(conn, tid)
    assert t["plan_date"] == TODAY.isoformat() and t["carry_count"] == 0
    v = tasks.day_view(conn, TODAY)
    assert v.on_hold == []
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
    assert "on_hold" in kinds and "resumed" in kinds


def test_hold_stops_timer_and_starting_timer_resumes(conn):
    tid = tasks.add_task(conn, "Report", plan_date=LAST_WEEK)
    timetrack.start(conn, tid)
    tasks.set_status(conn, tid, "on_hold")
    assert timetrack.running(conn) is None
    timetrack.start(conn, tid)
    t = tasks.get_task(conn, tid)
    assert t["status"] == "in_progress" and t["plan_date"] == TODAY.isoformat()


def test_repeating_task_on_hold_does_not_pile_up(conn):
    mon = date(2026, 12, 21)
    tid = tasks.add_task(conn, "Standup notes", plan_date=mon.isoformat())
    recurring.set_repeat(conn, tid, "daily")
    tasks.set_status(conn, tid, "on_hold")
    assert recurring.materialize(conn, mon + timedelta(days=1)) == []   # paused → no new copies


def test_hold_and_resume_from_the_web():
    with TestClient(app) as client:
        signed_in(client)
        client.post("/capture", data={"text": "Pause me"}, follow_redirects=False)
        with db.get_db(1) as c:
            tid = c.execute("SELECT id FROM tasks WHERE title = 'Pause me'").fetchone()[0]
        page = client.get("/").text
        assert 'value="on_hold"' in page                         # in the status menu and the More menu
        r = client.post(f"/task/{tid}/status", data={"status": "on_hold", "next": "/"}, follow_redirects=False)
        assert r.status_code == 303 and "hold" in r.headers["location"].lower()
        page = client.get("/").text
        assert 'id="onhold"' in page and "Resume (in progress)" in page
        client.post(f"/task/{tid}/status", data={"status": "pending", "next": "/"})
        with db.get_db(1) as c:
            assert tasks.get_task(c, tid)["status"] == "pending"


def test_old_database_gets_on_hold_and_keeps_indexes(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setattr(config, "DB_PATH", path)
    db.init_db()
    with db.get_db() as c:                     # simulate a pre-on_hold database
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
    old = sqlite3.connect(path)
    old.execute("PRAGMA writable_schema=ON")
    old.execute("UPDATE sqlite_master SET sql = ? WHERE name='tasks'", (sql.replace(",'on_hold'", ""),))
    old.commit(); old.close()
    db.init_db()
    with db.get_db() as c:
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
        idx = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tasks'")}
    assert "'on_hold'" in sql
    assert {"idx_tasks_user", "idx_tasks_plan", "idx_tasks_due"} <= idx


def test_older_updates_page_size_setting():
    with TestClient(app) as client:
        signed_in(client)
        client.post("/capture", data={"text": "Long running"}, follow_redirects=False)
        with db.get_db(1) as c:
            tid = c.execute("SELECT id FROM tasks WHERE title = 'Long running'").fetchone()[0]
            for i in range(15):
                tasks.add_update(c, tid, f"step {i}")
        page = client.get("/").text
        assert 'data-step="5"' in page and "Show 5 older updates" in page and "12 older" in page
        s = client.get("/settings").text
        assert 'name="updates_more"' in s
        form = {"morning_time": "09:00", "eod_time": "18:00", "due_alert_time": "11:00", "plan_cutoff": "11:00",
                "updates_shown": "3", "updates_more": "4", "waiting_stale_days": "14", "workdays": ["mon", "tue"]}
        client.post("/settings", data=form)
        page = client.get("/").text
        assert 'data-step="4"' in page and "Show 4 older updates" in page
