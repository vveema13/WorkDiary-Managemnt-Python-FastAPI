"""Status update (Review page) + a guard that page titles stay clean."""
import re
from datetime import date, timedelta

from fastapi.testclient import TestClient

from workdiary import milestones, notify, report, tasks
from workdiary.web import app

from conftest import signed_in


def test_status_update_sections(conn):
    today = tasks.today()
    start, end = tasks.period_bounds("week", today)
    a = tasks.add_task(conn, "Ship invoice export", plan_date=today.isoformat())
    tasks.add_update(conn, a, "Deployed to production")
    tasks.set_status(conn, a, "done")
    b = tasks.add_task(conn, "Ubona BOT", priority="high", plan_date=today.isoformat())
    tasks.set_status(conn, b, "in_progress")
    milestones.add(conn, b, "Bot development -> SIP trunking -> UAT")
    first = milestones.for_task(conn, b)[0]["id"]
    milestones.set_done(conn, first)
    tasks.add_update(conn, b, "SIP trunk configured on OZ side")
    tasks.add_confirmation(conn, b, "IVR mapping", waiting_on="KK Sir")
    nxt = (end + timedelta(days=2)).isoformat()
    tasks.add_task(conn, "Quarterly review", plan_date=nxt)
    rep = report.build(conn, start, end)
    text = rep["text"]
    assert text.startswith("Status update:")
    assert "- Ship invoice export — Deployed to production" in text
    assert "Ubona BOT: Bot development" in text                                  # milestone reached
    assert "Ubona BOT — 1/3 milestones, next: SIP trunking · SIP trunk configured on OZ side" in text
    assert "IVR mapping (from KK Sir" in text
    assert "Quarterly review" in text.split("Coming up next")[1]
    msg = report.as_message(rep)
    assert msg.kind == "status" and "1 done" in msg.summary


def test_status_update_web(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg) or {"browser": None})
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Write report"})
        client.post("/task/1/status", data={"status": "done"})
        page = client.get("/review").text
        assert 'id="status-text"' in page and "- Write report" in page and "Copy text" in page
        r = client.post("/review/send", data={"period": "week"}, follow_redirects=False)
        assert "Status+update+sent" in r.headers["location"] and sent[0].kind == "status"


def test_page_titles_are_clean():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Title check"})
        for path in ["/", "/waiting", "/documents", "/history", "/review", "/review?period=month", "/export",
                     "/settings", "/search?q=x", "/task/1", "/repeating", "/templates", "/week", "/account", "/admin/users"]:
            m = re.search(r"<title>(.*?)</title>", client.get(path).text, re.S)
            assert m and "<" not in m.group(1) and "document." not in m.group(1) and len(m.group(1)) < 120, path
