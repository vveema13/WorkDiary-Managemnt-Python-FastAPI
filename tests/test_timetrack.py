"""Time tracking."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from workdiary import auth, db, report, tasks, timetrack
from workdiary.web import app

from conftest import signed_in


def test_parse_and_format():
    assert [timetrack.parse_duration(x) for x in ["45m", "1h", "1h30m", "1h 30m", "1.5h", "90", "1:30", "2hrs"]] == \
        [45, 60, 90, 90, 90, 90, 90, 120]
    for bad in ["", "abc", "0", "25h", "-5m"]:
        with pytest.raises(ValueError):
            timetrack.parse_duration(bad)
    assert [timetrack.fmt(x) for x in (5, 60, 95)] == ["5m", "1h", "1h 35m"]


def test_timer_one_at_a_time(conn):
    a = tasks.add_task(conn, "Alpha")
    b = tasks.add_task(conn, "Beta")
    assert timetrack.start(conn, a) is None
    assert tasks.get_task(conn, a)["status"] == "in_progress"         # starting = working on it
    conn.execute("UPDATE time_entries SET started_at = ?", ((datetime.now() - timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S"),))
    assert timetrack.start(conn, b) == "Alpha"                         # switching stops the other
    assert timetrack.for_task(conn, a)["total"] == 50
    assert timetrack.running(conn)["task_id"] == b
    tasks.set_status(conn, b, "done")                                  # finishing stops the timer
    assert timetrack.running(conn) is None
    with pytest.raises(ValueError):
        timetrack.start(conn, b)
    assert timetrack.log(conn, a, "1h15m", note="meeting") == 75
    info = timetrack.for_task(conn, a)
    assert info["total"] == 125 and info["entries"][0]["note"] in ("meeting", "")
    eid = next(e["id"] for e in info["entries"] if e["note"] == "meeting")
    timetrack.edit(conn, eid, "30m")
    assert timetrack.for_task(conn, a)["total"] == 80
    timetrack.delete(conn, eid)
    assert timetrack.for_task(conn, a)["total"] == 50
    with pytest.raises(ValueError):
        timetrack.log(conn, a, "1h", (datetime.now() + timedelta(days=1)).date().isoformat())


def test_merge_keeps_time_and_summary(conn):
    a = tasks.add_task(conn, "Keep")
    b = tasks.add_task(conn, "Other")
    timetrack.log(conn, a, "1h")
    timetrack.log(conn, b, "30m")
    tasks.merge_tasks(conn, a, b)
    assert timetrack.for_task(conn, a)["total"] == 90
    t0 = tasks.today()
    s = timetrack.summary(conn, t0, t0)
    assert s["total"] == 90 and s["tasks"][0]["title"] == "Keep"
    start, end = tasks.period_bounds("week", t0)
    text = report.build(conn, start, end)["text"]
    assert "Time tracked: 1h 30m" in text and "Keep [1h 30m]" in text


def test_timer_web_and_privacy():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Tracked work"})
        r = client.post("/task/1/timer/start", data={"next": "/"}, follow_redirects=False)
        assert "Timer+started" in r.headers["location"]
        home = client.get("/").text
        assert 'class="timer-pill"' in home and "Stop timer" in home and "data-since" in home
        client.post("/task/1/time", data={"duration": "45m", "note": "call"})
        page = client.get("/task/1").text
        assert "⏱ Time" in page and "■ Stop timer" in page and "call" in page
        r = client.post("/timer/stop", follow_redirects=False)
        assert "Stopped" in r.headers["location"]
        assert 'class="timer-pill"' not in client.get("/").text
        assert "Tracked work" in client.get("/review").text.split("Time spent")[1]
        bad = client.post("/task/1/time", data={"duration": "lots"}, follow_redirects=False)
        assert "understand" in bad.headers["location"]
    with db.get_db() as c:
        asha = auth.create_user(c, "asha@example.com", "Asha", "asha-pass-1")
        auth.approve(c, asha, 1)
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as client:
        assert client.post("/task/1/timer/start").status_code == 404
        assert client.post("/task/1/time", data={"duration": "1h"}).status_code == 404
        assert client.post("/time/1/edit", data={"duration": "1h"}).status_code == 404
        assert client.post("/time/1/delete").status_code == 404
        assert "Tracked work" not in client.get("/review").text
        r = client.post("/timer/stop", follow_redirects=False)
        assert "No+timer" in r.headers["location"]
