from datetime import date, datetime, timedelta

import pytest

from workdiary import auth, db, digest, notify, scheduler, tasks

TODAY = date.today()
YESTERDAY = (TODAY - timedelta(days=1)).isoformat()
LAST_WEEK = (TODAY - timedelta(days=6)).isoformat()


# --------------------------------------------------------------------------- parsing

def test_parse_capture_tokens():
    base = date(2026, 12, 18)  # a Friday
    cap = tasks.parse_capture("Fix invoice export !high #Billing #urgent due:mon @3pm", base)
    assert cap.title == "Fix invoice export"
    assert cap.priority == "high"
    assert cap.tags == "billing,urgent"
    assert cap.due_date == "2026-12-21"
    assert cap.remind_at == "2026-12-18 15:00"
    assert cap.plan_date is None


def test_parse_capture_on_and_relative():
    base = date(2026, 12, 18)
    cap = tasks.parse_capture("Call vendor on:tomorrow due:+3 @09:30 p:low", base)
    assert cap.plan_date == "2026-12-19"
    assert cap.due_date == "2026-12-21"
    assert cap.remind_at == "2026-12-19 09:30"  # reminder lands on the planned day
    assert cap.priority == "low"


def test_parse_capture_keeps_unparseable_tokens():
    cap = tasks.parse_capture("Email @john about due:someday", date(2026, 12, 18))
    assert cap.title == "Email @john about due:someday"


def test_parse_capture_empty_title():
    with pytest.raises(ValueError):
        tasks.parse_capture("!high #x")


@pytest.mark.parametrize("tok,expected", [
    ("fri", date(2026, 12, 25)),       # next Friday, not today
    ("mon", date(2026, 12, 21)),
    ("+2w", date(2027, 1, 1)),
    ("-1", date(2026, 12, 17)),
    ("2026-12-31", date(2026, 12, 31)),
    ("nonsense", None),
])
def test_parse_day(tok, expected):
    assert tasks.parse_day(tok, date(2026, 12, 18)) == expected


@pytest.mark.parametrize("tok,expected", [("15:30", "15:30"), ("3pm", "15:00"), ("12am", "00:00"),
                                          ("9", "09:00"), ("25:00", None), ("13pm", None)])
def test_parse_time(tok, expected):
    assert tasks.parse_time(tok) == expected


# --------------------------------------------------------------------------- carry-forward

def _seed(c):
    ids = {
        "today": tasks.add_task(c, "Today task"),
        "yest": tasks.add_task(c, "Yesterday leftover", plan_date=YESTERDAY),
        "old": tasks.add_task(c, "Old leftover", plan_date=LAST_WEEK),
        "overdue": tasks.add_task(c, "Overdue thing", plan_date=YESTERDAY, due_date=YESTERDAY),
        "done_yest": tasks.add_task(c, "Finished yesterday", plan_date=YESTERDAY),
        "future": tasks.add_task(c, "Next week", plan_date=(TODAY + timedelta(days=3)).isoformat()),
    }
    tasks.set_status(c, ids["done_yest"], "done")
    return ids


def test_day_view_buckets(conn):
    ids = _seed(conn)
    v = tasks.day_view(conn, TODAY)
    assert [t["id"] for t in v.overdue] == [ids["overdue"]]
    assert {t["id"] for t in v.carried} == {ids["yest"], ids["old"]}   # overdue not duplicated here
    assert [t["id"] for t in v.planned] == [ids["today"]]
    assert [t["id"] for t in v.upcoming] == [ids["future"]]
    assert ids["done_yest"] in [t["id"] for t in v.done]  # completed today (by the clock)


def test_roll_reschedule_drop(conn):
    ids = _seed(conn)
    tasks.roll_to_today(conn, ids["yest"])
    t = tasks.get_task(conn, ids["yest"])
    assert t["plan_date"] == TODAY.isoformat() and t["carry_count"] == 1

    later = (TODAY + timedelta(days=2)).isoformat()
    tasks.move_task(conn, ids["old"], later)
    assert tasks.get_task(conn, ids["old"])["plan_date"] == later

    tasks.set_status(conn, ids["overdue"], "dropped")
    v = tasks.day_view(conn, TODAY)
    assert not v.overdue and not v.carried
    assert ids["yest"] in [t["id"] for t in v.planned]


def test_roll_all_and_past_day_history(conn):
    ids = _seed(conn)
    assert tasks.roll_all(conn) == 3  # yest, old, overdue (done one stays)
    v = tasks.day_view(conn, TODAY)
    assert not v.carried
    past = tasks.day_view(conn, date.fromisoformat(YESTERDAY))
    moved = {t["id"]: t["moved_to"] for t in past.moved_out}
    assert moved == {ids["yest"]: TODAY.isoformat(), ids["overdue"]: TODAY.isoformat()}


def test_capture_source_respects_cutoff(conn, monkeypatch):
    monkeypatch.setattr(tasks, "default_source", lambda c, at=None: "unplanned")
    tid = tasks.capture(conn, "Prod issue from support !high")
    assert tasks.get_task(conn, tid)["source"] == "unplanned"
    # Planning for a later day is always "planned"
    tid2 = tasks.capture(conn, "Prep slides on:tomorrow")
    assert tasks.get_task(conn, tid2)["source"] == "planned"


def test_default_source_uses_setting(conn):
    assert tasks.default_source(conn, datetime(2026, 12, 18, 9, 0)) == "planned"
    assert tasks.default_source(conn, datetime(2026, 12, 18, 14, 0)) == "unplanned"


def test_update_validation_is_atomic(conn):
    tid = tasks.add_task(conn, "Original")
    with pytest.raises(ValueError):
        tasks.update_task(conn, tid, title="Changed", priority="urgent")
    assert tasks.get_task(conn, tid)["title"] == "Original"


def test_search(conn):
    tid = tasks.add_task(conn, "Investigate 100% CPU", tags="ops,infra")
    tasks.save_notes(conn, TODAY.isoformat(), "CPU spike after deploy")
    found, notes = tasks.search(conn, "cpu")
    assert [t["id"] for t in found] == [tid] and len(notes) == 1
    assert [t["id"] for t in tasks.search(conn, "#ops")[0]] == [tid]
    assert tasks.search(conn, "#op")[0] == []          # tag search is exact
    assert [t["id"] for t in tasks.search(conn, "100%")[0]] == [tid]  # % is literal


# --------------------------------------------------------------------------- digests & notify

def test_morning_and_eod_digest(conn):
    _seed(conn)
    m = digest.morning(conn, TODAY)
    titles = [s.title for s in m.sections]
    assert titles[0].endswith("Overdue") and "Pending from earlier days" in titles[1]
    assert "1 planned · 2 carried over · 1 overdue" == m.summary
    e = digest.eod(conn, TODAY)
    assert e.summary.startswith("1 done · 4 still open")


def test_renderers(conn):
    _seed(conn)
    m = digest.morning(conn, TODAY)
    payload = notify.to_teams_payload(m)
    card = payload["attachments"][0]["content"]
    assert payload["type"] == "message" and card["type"] == "AdaptiveCard"
    assert any("Overdue thing" in b["text"] for b in card["body"])
    assert "<li" in notify.to_html(m) and "Overdue thing" in notify.to_text(m)


def test_digest_dedupe(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg) or {"macos": None})
    scheduler.run_morning()
    scheduler.run_morning()                 # second scheduled run the same day is skipped
    assert len(sent) == 1
    scheduler.run_morning(force=True)       # manual "send now" always goes
    assert len(sent) == 2


def test_failed_send_is_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: calls.append(1) or {"teams": "boom"})
    scheduler.run_eod()
    scheduler.run_eod()
    assert len(calls) == 2  # not marked as sent, so the catch-up / next attempt tries again


def test_task_reminders_fire_once(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg.title) or {"macos": None})
    tasks.add_task(conn, "Call bank", remind_at=f"{TODAY.isoformat()} 00:00")
    tasks.add_task(conn, "Later today", remind_at=f"{TODAY.isoformat()} 23:59")
    conn.commit()
    assert scheduler.run_task_reminders(datetime.combine(TODAY, datetime.min.time()).replace(hour=12)) == 1
    assert scheduler.run_task_reminders(datetime.combine(TODAY, datetime.min.time()).replace(hour=12)) == 0
    assert sent == ["⏰ Call bank"]


def test_due_alerts_once_per_task_per_day(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg) or {"macos": None})
    tasks.add_task(conn, "Report", due_date=TODAY.isoformat())
    conn.commit()
    scheduler.run_due_alerts()
    scheduler.run_due_alerts()
    assert len(sent) == 1 and "1 due today" in sent[0].summary


def test_catch_up_runs_missed_morning(monkeypatch, conn):
    ran = []
    monkeypatch.setattr(scheduler, "run_morning", lambda **k: ran.append("m"))
    monkeypatch.setattr(scheduler, "run_due_alerts", lambda **k: ran.append("d"))
    monkeypatch.setattr(scheduler, "run_eod", lambda **k: ran.append("e"))
    monday = date(2026, 12, 21)
    scheduler.catch_up(datetime.combine(monday, datetime.min.time()).replace(hour=10))
    assert ran == ["m"]          # 09:00 passed 1h ago; 11:00 due-alert not yet
    ran.clear()
    scheduler.catch_up(datetime(2026, 12, 19, 10, 0))  # Saturday
    assert ran == []


# --------------------------------------------------------------------------- progress updates

def test_updates_latest_shown_and_autostart(conn):
    tid = tasks.add_task(conn, "Migrate billing DB")
    other = tasks.add_task(conn, "Untouched")
    tasks.add_update(conn, tid, "Schema drafted")
    tasks.add_update(conn, tid, "Waiting on DBA review")
    assert tasks.get_task(conn, tid)["status"] == "in_progress"   # pending -> in progress on first update

    v = tasks.day_view(conn, TODAY)
    row = {t["id"]: t for t in v.planned}
    assert row[tid]["last_update"] == "Waiting on DBA review" and row[tid]["update_count"] == 2
    assert row[other]["last_update"] is None and row[other]["update_count"] == 0
    assert [u["text"] for u in tasks.get_updates(conn, tid)] == ["Waiting on DBA review", "Schema drafted"]


def test_update_validation_search_delete(conn):
    tid = tasks.add_task(conn, "Fix cache")
    with pytest.raises(ValueError):
        tasks.add_update(conn, tid, "   ")
    with pytest.raises(LookupError):
        tasks.add_update(conn, 999, "x")
    uid = tasks.add_update(conn, tid, "Found the race condition in Redis TTL")
    assert [t["id"] for t in tasks.search(conn, "race condition")[0]] == [tid]
    assert tasks.delete_update(conn, uid) == tid
    assert tasks.get_updates(conn, tid) == []
    tasks.add_update(conn, tid, "again")
    tasks.delete_task(conn, tid)                       # cascades
    assert conn.execute("SELECT COUNT(*) FROM task_updates").fetchone()[0] == 0


def test_update_in_digest(conn):
    tid = tasks.add_task(conn, "Release 2.3")
    tasks.add_update(conn, tid, "QA signed off")
    m = digest.eod(conn, TODAY)
    assert "💬" in notify.to_text(m) and "QA signed off" in notify.to_text(m)
    assert "QA signed off" in notify.to_html(m)


# --------------------------------------------------------------------------- pin / reminders / recent updates

def test_pinned_tasks_stay_on_todays_plan(conn):
    """Pinned = on Today's plan every day until done (never 'pending from earlier', never rolled)."""
    old = tasks.add_task(conn, "Long-running migration", plan_date=LAST_WEEK)
    tasks.set_pinned(conn, old, True)
    plain = tasks.add_task(conn, "Normal task")
    future = tasks.add_task(conn, "Pinned but planned next week",
                            plan_date=(TODAY + timedelta(days=5)).isoformat())
    tasks.set_pinned(conn, future, True)
    v = tasks.day_view(conn, TODAY)
    planned = [t["id"] for t in v.planned]
    assert planned[:2] == sorted([old, future], key=planned.index) and set(planned) == {old, plain, future}
    assert planned.index(plain) == 2                         # pinned first
    assert old not in [t["id"] for t in v.carried] and future not in [t["id"] for t in v.upcoming]
    assert {t["id"] for t in v.pinned} == {old, future}
    assert tasks.roll_all(conn) == 0                         # pinned tasks don't get "carried"
    assert "📌 Long-running migration" in notify.to_text(digest.morning(conn, TODAY))
    tasks.set_status(conn, old, "done")
    assert old not in [t["id"] for t in tasks.day_view(conn, TODAY).planned]
    tasks.set_pinned(conn, plain, True)
    assert [e["kind"] for e in tasks.task_events(conn, plain)][-1] == "pinned"


def test_pinned_overdue_shows_once(conn):
    tid = tasks.add_task(conn, "Pinned & late", plan_date=LAST_WEEK, due_date=YESTERDAY)
    tasks.set_pinned(conn, tid, True)
    v = tasks.day_view(conn, TODAY)
    ids = [t["id"] for t in v.overdue + v.carried + v.planned]
    assert ids == [tid] and v.overdue[0]["id"] == tid


def test_capture_pin_and_relative_reminder():
    now = datetime(2026, 12, 18, 14, 0)
    cap = tasks.parse_capture("Watch deploy !pin @30m", date(2026, 12, 18), now)
    assert cap.pinned and cap.title == "Watch deploy" and cap.remind_at == "2026-12-18 14:30"


@pytest.mark.parametrize("text,expected", [
    ("30m", "2026-12-18 14:30"),
    ("+2h", "2026-12-18 16:00"),
    ("90 minutes", "2026-12-18 15:30"),
    ("16:30", "2026-12-18 16:30"),
    ("9am", "2026-12-19 09:00"),            # already past today -> tomorrow
    ("tomorrow 10am", "2026-12-19 10:00"),
    ("mon 9:30", "2026-12-21 09:30"),
    ("2026-12-24T15:00", "2026-12-24 15:00"),  # from <input type=datetime-local>
    ("none", None),
])
def test_parse_remind(text, expected):
    assert tasks.parse_remind(text, datetime(2026, 12, 18, 14, 0)) == expected


def test_parse_remind_rejects_garbage():
    with pytest.raises(ValueError):
        tasks.parse_remind("whenever")


def test_set_reminder_rearms(conn):
    tid = tasks.add_task(conn, "Ping vendor")
    conn.execute("UPDATE tasks SET remind_at='2026-01-01 09:00', reminded_at='2026-01-01 09:00' WHERE id=?", (tid,))
    at = tasks.set_reminder(conn, tid, "1h")
    t = tasks.get_task(conn, tid)
    assert t["remind_at"] == at and t["reminded_at"] is None   # a new time fires again
    assert tasks.set_reminder(conn, tid, "none") is None
    assert tasks.get_task(conn, tid)["remind_at"] is None


def test_recent_and_older_updates(conn):
    tid = tasks.add_task(conn, "Big feature")
    for i in range(1, 6):
        tasks.add_update(conn, tid, f"step {i}")
    t = tasks.day_view(conn, TODAY).planned[0]
    assert [u["text"] for u in t["recent_updates"]] == ["step 5", "step 4", "step 3"]
    assert [u["text"] for u in t["older_updates"]] == ["step 2", "step 1"]
    db.set_settings(conn, {"updates_shown": "4"})
    t = tasks.day_view(conn, TODAY).planned[0]
    assert len(t["recent_updates"]) == 4 and len(t["older_updates"]) == 1


V1_TASKS = """CREATE TABLE tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
  priority TEXT NOT NULL DEFAULT 'medium' CHECK (priority IN ('high','medium','low')),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','in_progress','done','dropped')),
  tags TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'planned' CHECK (source IN ('planned','unplanned')),
  plan_date TEXT NOT NULL, original_date TEXT NOT NULL, carry_count INTEGER NOT NULL DEFAULT 0,
  due_date TEXT, remind_at TEXT, reminded_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  completed_at TEXT)"""


def test_migration_from_first_release_keeps_everything(tmp_path, monkeypatch):
    """A v1 database (no pinned, no 'waiting') upgrades in place; events/updates survive the table rebuild."""
    import sqlite3
    from workdiary import config
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(V1_TASKS)
    old.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL "
                "REFERENCES tasks(id) ON DELETE CASCADE, at TEXT NOT NULL, kind TEXT NOT NULL, from_date TEXT, to_date TEXT)")
    old.execute("INSERT INTO tasks(title, status, plan_date, original_date, created_at, updated_at) "
                "VALUES ('legacy', 'in_progress', '2026-12-01', '2026-12-01', '2026-12-01 09:00:00', '2026-12-01 09:00:00')")
    old.execute("INSERT INTO task_events(task_id, at, kind, to_date) VALUES (1, '2026-12-01 09:00:00', 'created', '2026-12-01')")
    old.execute("CREATE TABLE day_entries (date TEXT PRIMARY KEY, notes TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)")
    old.execute("INSERT INTO day_entries VALUES ('2026-12-01', 'old diary note', '2026-12-01 18:00:00')")
    old.commit(); old.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    db.init_db()
    db.init_db()  # idempotent
    with db.get_db() as c:                                       # first admin takes over the old diary
        assert auth.create_first_admin(c, "me@example.com", "Me", "password-1") == 1
    with db.get_db(1) as c:
        t = tasks.get_task(c, 1)
        assert t["title"] == "legacy" and t["status"] == "in_progress" and t["pinned"] == 0 and t["next_step"] == ""
        assert len(tasks.task_events(c, 1)) == 1
        assert tasks.get_notes(c, "2026-12-01") == "old diary note"      # notes survive the per-user rebuild
        tasks.add_confirmation(c, 1, "IVR mapping", blocking=True)   # new CHECK accepts 'waiting'
        assert tasks.get_task(c, 1)["status"] == "waiting"
    assert list((tmp_path / "backups").glob("premigration-*.db"))


V3_TASKS = V1_TASKS.replace("'in_progress','done','dropped'", "'in_progress','waiting','done','dropped'").replace(
    "completed_at TEXT)",
    "completed_at TEXT, pinned INTEGER NOT NULL DEFAULT 0, waiting_reason TEXT NOT NULL DEFAULT '', "
    "waiting_on TEXT NOT NULL DEFAULT '', trigger_condition TEXT NOT NULL DEFAULT '', next_step TEXT NOT NULL DEFAULT '', "
    "follow_up_date TEXT, waiting_since TEXT, confirmed_at TEXT, confirmation_note TEXT NOT NULL DEFAULT '')")


def test_migration_from_waiting_columns_unblocks_tasks(tmp_path, monkeypatch):
    """v3 put the whole task in 'waiting' (and off Today). v4 keeps the details as an open, non-blocking
    confirmation and puts the task back in progress."""
    import sqlite3
    from workdiary import config
    path = tmp_path / "v3.db"
    old = sqlite3.connect(path)
    old.execute(V3_TASKS)
    old.execute("INSERT INTO tasks(title, status, plan_date, original_date, created_at, updated_at, waiting_reason, "
                "waiting_on, trigger_condition, follow_up_date, waiting_since, pinned) VALUES ('SIP', 'waiting', ?, ?, "
                "'2026-12-01 09:00:00', '2026-12-01 09:00:00', 'Which IVR → BOT', 'KK Sir', 'UAT Done', '2026-12-21', "
                "'2026-12-18 16:34:00', 1)", (TODAY.isoformat(), TODAY.isoformat()))
    old.execute("INSERT INTO tasks(title, status, plan_date, original_date, created_at, updated_at, waiting_reason, "
                "confirmed_at, confirmation_note) VALUES ('Old', 'done', '2026-12-01', '2026-12-01', '2026-12-01 09:00:00', "
                "'2026-12-01 09:00:00', 'Vendor DPA', '2026-12-02 10:00:00', 'signed')")
    old.commit(); old.close()
    monkeypatch.setattr(config, "DB_PATH", path)
    db.init_db()
    db.init_db()
    with db.get_db() as c:                                       # first admin takes over the old diary
        assert auth.create_first_admin(c, "me@example.com", "Me", "password-1") == 1
    with db.get_db(1) as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(tasks)")}
        assert "waiting_reason" not in cols and "next_step" in cols
        t = tasks.get_task(c, 1)
        assert t["status"] == "in_progress" and t["pinned"] == 1
        cf = tasks.task_confirmations(c, 1)
        assert len(cf) == 1 and cf[0]["what"] == "Which IVR → BOT" and cf[0]["waiting_on"] == "KK Sir"
        assert cf[0]["blocking"] == 0 and cf[0]["status"] == "open" and cf[0]["follow_up_date"] == "2026-12-21"
        done = tasks.task_confirmations(c, 2)
        assert done[0]["status"] == "confirmed" and done[0]["answer"] == "signed"
        v = tasks.day_view(c, TODAY)
        assert 1 in [x["id"] for x in v.planned] and [x["task_id"] for x in v.waiting] == [1]


# --------------------------------------------------------------------------- waiting for confirmation

def _sip(conn, blocking=False, **kw):
    tid = tasks.add_task(conn, "UBONA TO OZ :: SIP trunking", priority="high", plan_date=TODAY.isoformat())
    tasks.set_status(conn, tid, "in_progress")
    cid = tasks.add_confirmation(conn, tid, "Which IVR selection goes to the BOT", waiting_on="Ubona",
                                 trigger="after UAT", blocking=blocking, **kw)
    return tid, cid


def test_awaiting_confirmation_does_not_stop_the_task(conn):
    """The user's case: work goes on; only one part waits for confirmation."""
    tid, cid = _sip(conn, follow_up="+3")
    t = tasks.get_task(conn, tid)
    assert t["status"] == "in_progress"                            # NOT moved to waiting
    v = tasks.day_view(conn, TODAY)
    row = next(x for x in v.planned if x["id"] == tid)             # still on Today's plan…
    assert [c["id"] for c in row["confirms"]] == [cid]             # …showing what it awaits
    assert [x["id"] for x in v.waiting] == [cid] and v.blocked == []
    assert tid in [x["id"] for x in v.open_all]
    assert "⏳ Awaiting: Which IVR" in tasks.get_updates(conn, tid)[0]["text"]
    tasks.resolve_confirmation(conn, cid, "Option 3 → BOT")
    t = tasks.get_task(conn, tid)
    assert t["status"] == "in_progress" and tasks.day_view(conn, TODAY).waiting == []
    assert tasks.get_updates(conn, tid)[0]["text"] == "✅ Confirmed: Which IVR selection goes to the BOT → Option 3 → BOT"


def test_blocking_confirmation_blocks_then_returns_to_today(conn):
    tid = tasks.add_task(conn, "Go-live", plan_date=LAST_WEEK)
    cid = tasks.add_confirmation(conn, tid, "Prod window", waiting_on="Ops", blocking=True)
    assert tasks.get_task(conn, tid)["status"] == "waiting"
    v = tasks.day_view(conn, TODAY)
    assert [x["id"] for x in v.blocked] == [tid]
    assert tid not in [x["id"] for x in v.overdue + v.carried + v.planned + v.open_all]
    assert tasks.roll_all(conn) == 0 and tasks.get_task(conn, tid)["plan_date"] == LAST_WEEK  # not carried
    tasks.resolve_confirmation(conn, cid, "Sat 2am")
    t = tasks.get_task(conn, tid)
    assert t["status"] == "in_progress" and t["plan_date"] == TODAY.isoformat() and t["carry_count"] == 0
    assert tid in [x["id"] for x in tasks.day_view(conn, TODAY).planned]
    assert [x["id"] for x in tasks.day_view(conn, date.fromisoformat(LAST_WEEK)).moved_out] == [tid]
    with pytest.raises(ValueError):
        tasks.resolve_confirmation(conn, cid)                      # already confirmed


def test_several_confirmations_task_unblocks_only_when_all_blocking_ones_clear(conn):
    tid = tasks.add_task(conn, "Launch")
    a = tasks.add_confirmation(conn, tid, "Pricing", blocking=True)
    b = tasks.add_confirmation(conn, tid, "Legal text", blocking=True)
    c_ = tasks.add_confirmation(conn, tid, "Logo colour")             # non-blocking
    tasks.resolve_confirmation(conn, a)
    assert tasks.get_task(conn, tid)["status"] == "waiting"
    tasks.cancel_confirmation(conn, b)
    assert tasks.get_task(conn, tid)["status"] == "in_progress"
    assert [x["id"] for x in tasks.open_confirmations(conn)] == [c_]
    tasks.update_confirmation(conn, c_, blocking=True)                # becomes blocking → task blocked
    assert tasks.get_task(conn, tid)["status"] == "waiting"
    tasks.set_status(conn, tid, "in_progress")                        # unblock by hand: keeps tracking
    assert tasks.get_task(conn, tid)["status"] == "in_progress"
    assert tasks.open_confirmations(conn)[0]["blocking"] == 0


def test_partial_confirmation_keeps_waiting(conn):
    tid, cid = _sip(conn)
    tasks.partial_confirmation(conn, cid, "Options 1–2 confirmed", "Option 3 routing", "+2")
    cf = tasks.get_confirmation(conn, cid)
    assert cf["status"] == "open" and cf["what"] == "Option 3 routing"
    assert cf["follow_up_date"] == (TODAY + timedelta(days=2)).isoformat()
    assert tasks.get_updates(conn, tid)[0]["text"].startswith("◐ Partly confirmed: Options 1–2")
    with pytest.raises(ValueError):
        tasks.partial_confirmation(conn, cid, "  ")


def test_waiting_flags_and_ordering(conn):
    t1, quiet = _sip(conn)
    conn.execute("UPDATE confirmations SET created_at = ? WHERE id = ?",
                 ((TODAY - timedelta(days=20)).isoformat() + " 09:00:00", quiet))
    conn.execute("UPDATE task_updates SET at = ? WHERE task_id = ?", ((TODAY - timedelta(days=20)).isoformat() + " 09:00:00", t1))
    t2 = tasks.add_task(conn, "Chase me", priority="low")
    due = tasks.add_confirmation(conn, t2, "Budget", follow_up="today")
    t3 = tasks.add_task(conn, "Fresh")
    fresh = tasks.add_confirmation(conn, t3, "Specs", follow_up="+5")
    items = tasks.open_confirmations(conn, TODAY)
    assert [x["id"] for x in items] == [due, quiet, fresh]
    assert items[0]["followup_due"] and items[1]["stale"] and items[1]["waiting_days"] == 20
    assert not items[2]["stale"] and not items[2]["followup_due"]


def test_cannot_wait_on_closed_task_or_block_by_status(conn):
    tid = tasks.add_task(conn, "Finished")
    tasks.set_status(conn, tid, "done")
    with pytest.raises(ValueError):
        tasks.add_confirmation(conn, tid, "x")
    other = tasks.add_task(conn, "Open")
    with pytest.raises(ValueError):
        tasks.set_status(conn, other, "waiting")                        # blocking only via a confirmation
    _, cid = _sip(conn)
    tasks.set_status(conn, _, "done")                                   # done task's confirmations leave the panel
    assert tasks.open_confirmations(conn) == []


def test_capture_wait_tokens(conn):
    tid = tasks.capture(conn, "SIP trunking go-live !wait !high")
    t = tasks.get_task(conn, tid)
    assert t["status"] == "pending" and t["title"] == "SIP trunking go-live" and t["priority"] == "high"
    assert len(tasks.task_confirmations(conn, tid)) == 1
    tid2 = tasks.capture(conn, "Prod deploy !blocked")
    assert tasks.get_task(conn, tid2)["status"] == "waiting"


def test_followup_alert_and_digest(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg) or {"macos": None})
    _sip(conn, follow_up="today")
    conn.commit()
    scheduler.run_due_alerts()
    scheduler.run_due_alerts()                                        # once per day
    assert len(sent) == 1 and "1 confirmation(s) to chase" in sent[0].summary
    text = notify.to_text(sent[0])
    assert "confirm: Which IVR selection goes to the BOT" in text and "when: after UAT" in text
    m = digest.morning(conn, TODAY)
    assert "⏳ Awaiting confirmation" in [s.title for s in m.sections] and "1 awaiting confirmation" in m.summary
    assert "⏳ Still awaiting confirmation" in [s.title for s in digest.eod(conn, TODAY).sections]


def test_task_reminder_fires_for_blocked(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg.title) or {"macos": None})
    tid, _ = _sip(conn, blocking=True)
    tasks.set_reminder(conn, tid, f"{TODAY.isoformat()} 00:00")
    conn.commit()
    assert scheduler.run_task_reminders(datetime.combine(TODAY, datetime.min.time()).replace(hour=1)) == 1


def test_search_finds_confirmation_fields(conn):
    tid, _ = _sip(conn)
    assert [t["id"] for t in tasks.search(conn, "IVR selection")[0]] == [tid]
    assert [t["id"] for t in tasks.search(conn, "after UAT")[0]] == [tid]


# --------------------------------------------------------------------------- attachments / remove confirmation

def test_delete_confirmation_added_by_mistake(conn):
    tid, cid = _sip(conn, blocking=True)
    assert tasks.get_task(conn, tid)["status"] == "waiting"
    assert any(u["text"].startswith("⏳ Awaiting:") for u in tasks.get_updates(conn, tid))
    tasks.delete_confirmation(conn, cid)
    assert tasks.task_confirmations(conn, tid) == []                      # gone completely…
    assert not any(u["text"].startswith("⏳ Awaiting:") for u in tasks.get_updates(conn, tid))  # …timeline too
    assert tasks.get_task(conn, tid)["status"] == "in_progress"           # and the task is unblocked
    other = tasks.add_task(conn, "x")
    c2 = tasks.add_confirmation(conn, other, "kept")
    tasks.cancel_confirmation(conn, c2)                                    # 'not needed' keeps history
    assert tasks.task_confirmations(conn, other)[0]["status"] == "cancelled"


def test_attachments_save_link_delete(conn):
    import io
    from workdiary import attachments
    tid, cid = _sip(conn)
    uid = tasks.add_update(conn, tid, "mail from Ubona")
    a1 = attachments.save(conn, tid, "../../etc/passwd", io.BytesIO(b"x"))          # path tricks neutralised
    a2 = attachments.save(conn, tid, "IVR map.pdf", io.BytesIO(b"%PDF-1"), update_id=uid)
    a3 = attachments.save(conn, tid, "signoff.png", io.BytesIO(b"png"), confirmation_id=cid)
    row = attachments.get(conn, a1)
    assert row["filename"] == "passwd" and attachments.path_of(row).read_bytes() == b"x"
    assert attachments.root() in attachments.path_of(row).parents
    assert attachments.get(conn, a2)["mime"] == "application/pdf"
    v = tasks.day_view(conn, TODAY)
    t = next(x for x in v.planned if x["id"] == tid)
    assert t["file_count"] == 3
    assert [a["id"] for a in t["recent_updates"][0]["files"]] == [a2]
    assert [a["id"] for a in t["confirms"][0]["files"]] == [a3]
    assert [a["id"] for a in v.waiting[0]["files"]] == [a3]
    with pytest.raises(ValueError):
        attachments.save(conn, tid, "empty.txt", io.BytesIO(b""))
    other = tasks.add_task(conn, "other")
    with pytest.raises(ValueError):
        attachments.save(conn, other, "x.txt", io.BytesIO(b"x"), update_id=uid)   # update of another task
    tasks.delete_update(conn, uid)
    assert attachments.get(conn, a2)["update_id"] is None                         # file stays on the task
    p = attachments.path_of(attachments.get(conn, a3))
    attachments.delete(conn, a3)
    assert not p.exists()
    tasks.delete_task(conn, tid)
    assert not (attachments.root() / str(tid)).exists()


def test_attachment_size_limit_and_all_or_nothing(conn, monkeypatch):
    import io
    from workdiary import attachments
    monkeypatch.setattr(attachments, "MAX_BYTES", 10)
    tid = tasks.add_task(conn, "t")
    with pytest.raises(ValueError, match="larger"):
        attachments.save_many(conn, tid, [("ok.txt", io.BytesIO(b"small")), ("big.bin", io.BytesIO(b"x" * 11))])
    conn.rollback()
    assert list((attachments.root() / str(tid)).glob("*")) == []                  # first file cleaned up too


def test_backup_mirrors_attachments(conn, tmp_path):
    import io
    from workdiary import attachments, config, export
    tid = tasks.add_task(conn, "t")
    attachments.save(conn, tid, "a.txt", io.BytesIO(b"hello"))
    conn.commit()
    export.backup_db()
    copied = list((config.BACKUP_DIR / "attachments").rglob("*.txt"))
    assert len(copied) == 1 and copied[0].read_bytes() == b"hello"


def test_pinned_update_always_shown(conn):
    tid = tasks.add_task(conn, "SIP trunking")
    first = tasks.add_update(conn, tid, "Key decision: use port 5060")
    for i in range(5):
        tasks.add_update(conn, tid, f"progress {i}")
    t = tasks.attach_updates(conn, [tasks.get_task(conn, tid)], shown=3)[0]
    assert first in [u["id"] for u in t["older_updates"]]               # buried before pinning
    tasks.pin_update(conn, first)
    t = tasks.attach_updates(conn, [tasks.get_task(conn, tid)], shown=3)[0]
    assert [u["id"] for u in t["pinned_updates"]] == [first]
    assert len(t["recent_updates"]) == 3 and first not in [u["id"] for u in t["recent_updates"] + t["older_updates"]]
    assert t["last_update"] == "progress 4"                              # "latest" is still the newest
    tasks.pin_update(conn, first)                                        # toggle off
    assert tasks.attach_updates(conn, [tasks.get_task(conn, tid)])[0]["pinned_updates"] == []
    with pytest.raises(LookupError):
        tasks.pin_update(conn, 999)


# --------------------------------------------------------------------------- milestones

UBONA_FLOW = "Bot development -> SIP trunking -> Testing -> Operation team testing -> UAT Signoff -> Go Live"


def test_milestones_flow_and_dates(conn):
    from workdiary import milestones as ms
    tid = tasks.add_task(conn, "Ubona BOT")
    assert ms.parse_titles("1. A\n- B\n• C") == ["A", "B", "C"]
    ids = ms.add(conn, tid, UBONA_FLOW)
    assert len(ids) == 6
    info = ms.summarize(ms.for_task(conn, tid))
    assert info["ms_done"] == 0 and info["ms_current"]["title"] == "Bot development"
    ms.set_done(conn, ids[0], True, YESTERDAY)                            # ticked late: done date tracked
    ms.set_done(conn, ids[1])
    info = ms.summarize(ms.for_task(conn, tid))
    assert info["ms_done"] == 2 and info["ms_current"]["title"] == "Testing"
    assert ms.for_task(conn, tid)[0]["done_at"].startswith(YESTERDAY)
    notes = [u["text"] for u in tasks.get_updates(conn, tid)]
    assert any("Milestone 2 of 6 done: SIP trunking" in n for n in notes)
    ms.set_done(conn, ids[1], False)                                        # untick
    assert ms.summarize(ms.for_task(conn, tid))["ms_current"]["title"] == "SIP trunking"
    assert any("reopened: SIP trunking" in n for n in [u["text"] for u in tasks.get_updates(conn, tid)])
    with pytest.raises(ValueError):
        ms.set_done(conn, ids[2], True, (TODAY + timedelta(days=1)).isoformat())   # no future done dates
    ms.edit(conn, ids[2], target_date=YESTERDAY)
    info = ms.summarize(ms.for_task(conn, tid))
    assert info["milestones"][2]["late"] and len(info["ms_late"]) == 1
    ms.move(conn, ids[5], -1)                                               # Go Live above UAT
    assert [m["title"] for m in ms.for_task(conn, tid)][-2:] == ["Go Live", "UAT Signoff"]
    ms.delete(conn, ids[5])
    assert [m["position"] for m in ms.for_task(conn, tid)] == [1, 2, 3, 4, 5]
    oz = tasks.add_task(conn, "OZ BOT")
    ms.copy_from(conn, oz, tid)                                             # reuse the flow
    assert [m["title"] for m in ms.for_task(conn, oz)][0] == "Bot development"
    assert all(m["done_at"] is None for m in ms.for_task(conn, oz))
    assert tid in [t["id"] for t in tasks.search(conn, "Operation team")[0]]
    t = next(x for x in tasks.day_view(conn, TODAY).open_all if x["id"] == tid)
    assert t["ms_total"] == 5


def test_milestone_advance_warning_and_reminder(conn, monkeypatch):
    from workdiary import milestones as ms
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg) or {"macos": None})
    tid = tasks.add_task(conn, "Ubona BOT")
    a, b, c3 = ms.add(conn, tid, "Testing -> UAT Signoff -> Go Live")
    ms.edit(conn, a, target_date=(TODAY + timedelta(days=2)).isoformat())   # 2 days left, default warn 2 → alert
    ms.edit(conn, b, target_date=(TODAY + timedelta(days=5)).isoformat())   # outside window → no alert
    ms.edit(conn, c3, target_date=(TODAY + timedelta(days=5)).isoformat(), warn_days=7)   # wider window → alert
    conn.commit()
    scheduler.run_due_alerts()
    scheduler.run_due_alerts()                                              # once per milestone per day
    assert len(sent) == 1 and "2 milestone(s)" in sent[0].summary
    text = notify.to_text(sent[0])
    assert "Testing — 2 days left" in text and "Go Live — 5 days left" in text and "UAT Signoff" not in text
    assert "🏁 Milestones due soon or late" in [s.title for s in digest.morning(conn, TODAY).sections]
    ms.set_done(conn, a); conn.commit()
    assert [m["id"] for m in ms.alerts(conn)] == [c3]                       # done → no more alerts
    # one-off reminder with a note
    ms.set_reminder(conn, b, f"{TODAY.isoformat()}T09:00", "Ask Ops for the test report")
    conn.commit()
    now = datetime.combine(TODAY, datetime.min.time()).replace(hour=10)
    sent.clear()
    assert scheduler.run_task_reminders(now) == 1
    assert scheduler.run_task_reminders(now) == 0
    assert sent[0].title == "🏁 UAT Signoff" and sent[0].summary == "Ask Ops for the test report"
    with pytest.raises(ValueError):
        ms.edit(conn, b, warn_days=99)


def test_merge_tasks_moves_everything(conn):
    import io
    from workdiary import attachments, milestones as ms
    a = tasks.add_task(conn, "Ubona BOT :: Testing", tags="ubona")
    b = tasks.add_task(conn, "UBONA TO OZ :: SIP trunking", priority="high", tags="sip,ubona", due_date=TODAY.isoformat())
    tasks.set_status(conn, b, "in_progress")
    tasks.add_update(conn, a, "UAT number shared")
    tasks.add_update(conn, b, "curl received")
    tasks.add_confirmation(conn, b, "Which IVR goes to BOT")
    fid = attachments.save(conn, b, "flow.pdf", io.BytesIO(b"%PDF"))
    ms.add(conn, a, "Bot development")
    ms.add(conn, b, "SIP trunking")
    tasks.merge_tasks(conn, a, b, "Ubona :: BOT + SIP trunking")
    assert tasks.get_task(conn, b) is None
    t = tasks.get_task(conn, a)
    assert t["title"] == "Ubona :: BOT + SIP trunking" and t["priority"] == "high" and t["status"] == "in_progress"
    assert t["tags"] == "ubona,sip" and t["due_date"] == TODAY.isoformat()
    texts = [u["text"] for u in tasks.get_updates(conn, a)]
    assert "UAT number shared" in texts and "curl received" in texts and any("Merged task" in x for x in texts)
    assert len(tasks.task_confirmations(conn, a)) == 1
    f = attachments.get(conn, fid)
    assert f["task_id"] == a and attachments.path_of(f).read_bytes() == b"%PDF"
    assert [m["title"] for m in ms.for_task(conn, a)] == ["Bot development", "SIP trunking"]
    with pytest.raises(ValueError):
        tasks.merge_tasks(conn, a, a)


def test_milestone_insert_after_and_reorder(conn):
    from workdiary import milestones as ms
    tid = tasks.add_task(conn, "Ubona")
    a, b, c3 = ms.add(conn, tid, "Bot Development -> Testing -> Go-Live")
    ms.add(conn, tid, "SIP Trunking", after=a)                          # right after #1
    ms.add(conn, tid, "UAT Signoff", after=b)                           # right after Testing
    ms.add(conn, tid, "Kick-off", after=0)                              # at the start
    assert [m["title"] for m in ms.for_task(conn, tid)] == [
        "Kick-off", "Bot Development", "SIP Trunking", "Testing", "UAT Signoff", "Go-Live"]
    ids = [m["id"] for m in ms.for_task(conn, tid)]
    ms.reorder(conn, tid, ids[1:] + ids[:1])                            # drag Kick-off to the end
    assert ms.for_task(conn, tid)[-1]["title"] == "Kick-off"
    assert [m["position"] for m in ms.for_task(conn, tid)] == [1, 2, 3, 4, 5, 6]
    with pytest.raises(ValueError):
        ms.reorder(conn, tid, ids[:3])                                  # incomplete list refused
    other = tasks.add_task(conn, "Other")
    with pytest.raises(ValueError):
        ms.add(conn, other, "X", after=a)                               # milestone of another task


def test_reminder_note_is_what_you_get_notified_about(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg) or {"macos": None})
    tid = tasks.add_task(conn, "Ubona BOT")
    noon = datetime.combine(TODAY, datetime.min.time()).replace(hour=12)
    tasks.set_reminder(conn, tid, "11:00", now=noon.replace(hour=9), note="Send UAT report to Radhe")
    conn.commit()
    assert scheduler.run_task_reminders(noon) == 1
    assert sent[0].title == "⏰ Send UAT report to Radhe" and "Ubona BOT" in sent[0].summary
    # same time again with a new note re-arms it
    tasks.set_reminder(conn, tid, f"{TODAY.isoformat()} 11:00", note="Chase Ops"); conn.commit()
    assert scheduler.run_task_reminders(noon) == 1 and sent[-1].title == "⏰ Chase Ops"
    tasks.set_reminder(conn, tid, "none"); conn.commit()
    t = tasks.get_task(conn, tid)
    assert t["remind_at"] is None and t["remind_note"] is None
