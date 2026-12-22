"""Repeating tasks."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from workdiary import auth, db, milestones, recurring, tasks
from workdiary.web import app

from conftest import signed_in

MON = date(2026, 12, 21)


def test_rules_parse_and_describe():
    assert recurring.parse_rule("every:day") == "daily"
    assert recurring.parse_rule("weekday") == "weekdays"
    assert recurring.parse_rule("every:thu,mon") == "weekly:mon,thu"
    assert recurring.parse_rule("weekly:Friday") == "weekly:fri"
    assert recurring.parse_rule("week", start=MON) == "weekly:mon"
    assert recurring.parse_rule("month", start=date(2026, 12, 15)) == "monthly:15"
    assert recurring.parse_rule("every:month:last") == "monthly:last"
    with pytest.raises(ValueError):
        recurring.parse_rule("every:blursday")
    with pytest.raises(ValueError):
        recurring.parse_rule("month:40")
    assert recurring.describe("weekly:mon,thu") == "Every Mon, Thu"
    assert recurring.describe("monthly:1") == "Monthly on the 1st" and recurring.describe("monthly:22") == "Monthly on the 22nd"


def test_occurs_on():
    assert recurring.occurs_on("weekdays", MON) and not recurring.occurs_on("weekdays", MON + timedelta(days=5))
    assert recurring.occurs_on("monthly:31", date(2027, 2, 28))       # short month → last day
    assert recurring.occurs_on("monthly:last", date(2026, 12, 31)) and not recurring.occurs_on("monthly:last", date(2026, 12, 30))
    assert recurring.next_dates("weekly:mon,thu", MON) == [MON + timedelta(days=3), MON + timedelta(days=7), MON + timedelta(days=10)]


def test_copies_appear_without_pile_up(conn):
    tid = tasks.add_task(conn, "Weekly report", priority="high", tags="ops", plan_date=MON.isoformat(),
                         due_date=(MON + timedelta(days=1)).isoformat())
    milestones.add(conn, tid, "Collect numbers -> Send")
    assert recurring.set_repeat(conn, tid, "mon,thu") == "Every Mon, Thu"
    thu = MON + timedelta(days=3)
    assert recurring.materialize(conn, MON) == []                       # today's copy is the task itself
    assert recurring.materialize(conn, thu) == []                       # previous one still open → no pile-up
    tasks.set_status(conn, tid, "done")
    new = recurring.materialize(conn, thu)
    assert len(new) == 1 and recurring.materialize(conn, thu) == []     # once per day
    t = tasks.get_task(conn, new[0])
    assert (t["title"], t["priority"], t["tags"], t["plan_date"]) == ("Weekly report", "high", "ops", thu.isoformat())
    assert t["due_date"] == (thu + timedelta(days=1)).isoformat()      # same offset as before
    assert [m["title"] for m in milestones.for_task(conn, new[0])] == ["Collect numbers", "Send"]
    assert recurring.materialize(conn, thu + timedelta(days=1)) == []  # Friday isn't a repeat day
    tasks.update_task(conn, new[0], title="Weekly report v2")          # edit the latest copy → next copies follow
    tasks.set_status(conn, new[0], "done")
    nxt = recurring.materialize(conn, MON + timedelta(days=7))
    assert tasks.get_task(conn, nxt[0])["title"] == "Weekly report v2"
    recurring.stop(conn, nxt[0])
    tasks.set_status(conn, nxt[0], "done")
    assert recurring.materialize(conn, MON + timedelta(days=10)) == []


def test_until_and_capture_token(conn):
    tid = tasks.capture(conn, "Standup notes every:weekday #team", base=MON)
    assert tasks.get_task(conn, tid)["recurrence_id"]
    tasks.set_status(conn, tid, "done")
    rid = tasks.get_task(conn, tid)["recurrence_id"]
    conn.execute("UPDATE recurrences SET until = ? WHERE id = ?", ((MON + timedelta(days=1)).isoformat(), rid))
    assert len(recurring.materialize(conn, MON + timedelta(days=1))) == 1
    tasks.set_status(conn, tasks.rows(conn, "SELECT id FROM tasks ORDER BY id DESC LIMIT 1")[0]["id"], "done")
    assert recurring.materialize(conn, MON + timedelta(days=2)) == []  # past 'until'
    with pytest.raises(ValueError):
        tasks.capture(conn, "Bad every:blursday")
    assert tasks.rows(conn, "SELECT COUNT(*) AS n FROM tasks WHERE title = 'Bad'")[0]["n"] == 0


def test_rules_are_private(conn):
    tid = tasks.add_task(conn, "Owner weekly", plan_date=MON.isoformat())
    recurring.set_repeat(conn, tid, "daily")
    tasks.set_status(conn, tid, "done")
    conn.commit()
    with db.get_db() as c:
        asha = auth.create_user(c, "asha@example.com", "Asha", "asha-pass-1")
        auth.approve(c, asha, 1)
    with db.get_db(asha) as c:
        assert recurring.materialize(c, MON + timedelta(days=1)) == []
        assert recurring.list_rules(c) == []
        with pytest.raises(LookupError):
            recurring.set_repeat(c, tid, "daily")
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as client:
        assert client.post(f"/task/{tid}/repeat", data={"kind": "daily"}).status_code == 404
        assert client.post(f"/task/{tid}/repeat/stop").status_code == 404
        assert "Owner weekly" not in client.get("/repeating").text


def test_repeat_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Invoices"})
        r = client.post("/task/1/repeat", data={"kind": "weekly", "days": ["mon", "thu"], "next": "/task/1"},
                        follow_redirects=False)
        assert "repeats" in r.headers["location"]
        page = client.get("/task/1").text
        assert "Every Mon, Thu" in page and "Stop repeating" in page and "Next copies" in page
        assert "↻ Every Mon, Thu" in client.get("/").text
        assert "Invoices" in client.get("/repeating").text
        r = client.post("/task/1/repeat", data={"kind": "weekly", "next": "/"}, follow_redirects=False)
        assert "Tick+at+least" in r.headers["location"]
        client.post("/task/1/repeat", data={"kind": "monthly", "month_day": "last"})
        assert "Monthly, last day" in client.get("/task/1").text
        client.post("/task/1/repeat/stop")
        assert "Nothing repeats yet" in client.get("/repeating").text
