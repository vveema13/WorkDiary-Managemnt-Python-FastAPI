"""Task templates."""
import pytest
from fastapi.testclient import TestClient

from workdiary import auth, db, milestones, tasks, tasktemplates
from workdiary.web import app

from conftest import signed_in


def test_save_and_use(conn):
    tid = tasks.add_task(conn, "Onboard new bot vendor", priority="high", tags="bots", description="Checklist inside")
    milestones.add(conn, tid, "Bot dev -> SIP -> UAT -> Go-live")
    tpl = tasktemplates.save_from_task(conn, tid, "Bot onboarding")
    assert tasktemplates.save_from_task(conn, tid, "bot onboarding") == tpl          # same name updates
    new = tasktemplates.use(conn, tpl, "Onboard Gnani")
    t = tasks.get_task(conn, new)
    assert (t["title"], t["priority"], t["tags"], t["description"]) == ("Onboard Gnani", "high", "bots", "Checklist inside")
    assert [m["title"] for m in milestones.for_task(conn, new)] == ["Bot dev", "SIP", "UAT", "Go-live"]
    assert all(m["done_at"] is None for m in milestones.for_task(conn, new))
    assert tasktemplates.list_all(conn)[0]["ms_list"] == ["Bot dev", "SIP", "UAT", "Go-live"]
    assert tasktemplates.delete(conn, tpl) == "Bot onboarding" and tasktemplates.list_all(conn) == []


def test_templates_web_and_privacy():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Monthly invoices #finance"})
        client.post("/task/1/milestones", data={"text": "Collect -> Check -> Send"})
        r = client.post("/task/1/save-template", data={"name": "Invoices", "next": "/"}, follow_redirects=False)
        assert "template" in r.headers["location"]
        home = client.get("/").text
        assert "📋 <span class=\"act-l\">Templates" in home and "Collect → Check → Send" in home
        r = client.post("/templates/1/use", data={"text": "December invoices", "day": "", "next": "/"}, follow_redirects=False)
        assert "Added+%232" in r.headers["location"] or "Added #2" in r.headers["location"]
        assert "December invoices" in client.get("/").text
        assert "Invoices" in client.get("/templates").text
    with db.get_db() as c:
        asha = auth.create_user(c, "asha@example.com", "Asha", "asha-pass-1")
        auth.approve(c, asha, 1)
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as client:
        assert "Invoices" not in client.get("/templates").text
        assert client.post("/templates/1/use", data={"next": "/"}).status_code == 404
        assert client.post("/templates/1/delete").status_code == 404
        assert client.post("/task/1/save-template", data={"name": "x"}).status_code == 404
