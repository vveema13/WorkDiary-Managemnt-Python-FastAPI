from datetime import date, timedelta

from fastapi.testclient import TestClient

from workdiary import db, tasks
from workdiary.web import app

from conftest import signed_in


def test_pages_render_and_capture_flow():
    with signed_in(TestClient(app)) as client:
        r = client.post("/capture", data={"text": "Write report !high #docs due:fri", "source": "planned"},
                        follow_redirects=False)
        assert r.status_code == 303 and "Added" in r.headers["location"]

        with db.get_db(1) as c:
            tasks.add_task(c, "Old thing", plan_date=(date.today() - timedelta(days=2)).isoformat())

        home = client.get("/")
        assert home.status_code == 200
        assert "Write report" in home.text and "Pending from earlier days" in home.text

        r = client.post("/roll-all", data={"next": "/"}, follow_redirects=False)
        assert "Rolled+1" in r.headers["location"] or "Rolled%201" in r.headers["location"]

        for path in ["/history", "/review", "/review?period=month", "/search?q=report", "/search?q=%23docs",
                     "/settings", "/export", "/export/json", "/export/csv", "/export/md", "/task/1",
                     "/preview/morning", "/preview/eod", f"/?d={date.today() - timedelta(days=2)}",
                     f"/?d={date.today() + timedelta(days=3)}"]:
            assert client.get(path).status_code == 200, path

        r = client.post("/task/1/status", data={"status": "done", "next": "/"}, follow_redirects=False)
        assert r.status_code == 303
        assert "Write report" in client.get("/").text.split("Done today")[1]


def test_open_redirect_blocked():
    with signed_in(TestClient(app)) as client:
        r = client.post("/notes", data={"day": date.today().isoformat(), "notes": "x",
                                        "next": "//evil.example"}, follow_redirects=False)
        assert r.headers["location"].startswith("/?")


def test_settings_validation():
    with signed_in(TestClient(app)) as client:
        r = client.post("/settings", data={"morning_time": "9am", "eod_time": "18:00", "due_alert_time": "11:00",
                                           "plan_cutoff": "11:00", "workdays": ["mon"]}, follow_redirects=False)
        assert "Invalid" in client.get(r.headers["location"]).text
        r = client.post("/settings", data={"morning_time": "08:45", "eod_time": "18:00", "due_alert_time": "11:00",
                                           "plan_cutoff": "11:00", "workdays": ["mon", "fri"],
                                           "notify_teams": "1"}, follow_redirects=False)
        with db.get_db(1) as c:
            s = db.get_settings(c)
        assert s["morning_time"] == "08:45" and s["workdays"] == "mon,fri" and s["notify_teams"] == "1"


def test_update_flow_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Ongoing thing", "source": "planned"})
        r = client.post("/task/1/update", data={"text": "Halfway there", "next": "/"}, follow_redirects=False)
        assert r.status_code == 303
        home = client.get("/").text
        assert "Halfway there" in home and "in progress" in home
        client.post("/task/1/update", data={"text": "Almost done", "next": "/"})
        home = client.get("/").text
        assert "Almost done" in home and "Halfway there" in home  # both of the last 3 shown
        page = client.get("/task/1").text
        assert "Halfway there" in page and "Almost done" in page
        client.post("/update/2/delete", data={"next": "/"})
        assert "Almost done" not in client.get("/").text
        assert client.post("/task/99/update", data={"text": "x"}).status_code == 404


def test_pin_remind_and_updates_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Ongoing epic", "source": "planned"})
        client.post("/task/1/pin", data={"pinned": "1", "next": "/"})
        home = client.get("/").text
        assert 'class="task p-medium st-pending is-pinned"' in home

        r = client.post("/task/1/remind", data={"when": "30m", "next": "/"}, follow_redirects=False)
        assert "reminder+set" in r.headers["location"]
        assert 'class="rtime"' in client.get("/").text
        r = client.post("/task/1/remind", data={"when": "garbage", "next": "/"}, follow_redirects=False)
        assert "understand" in client.get(r.headers["location"]).text
        client.post("/task/1/remind", data={"when": "2026-12-31T09:15", "next": "/"})
        with db.get_db(1) as c:
            assert tasks.get_task(c, 1)["remind_at"] == "2026-12-31 09:15"

        for i in range(5):
            client.post("/task/1/update", data={"text": f"note {i}", "next": "/"})
        home = client.get("/").text
        assert "note 4" in home and "note 2" in home and "2 older updates" in home

        client.post("/task/1/pin", data={"pinned": "0", "next": "/"})
        home = client.get("/").text
        assert "is-pinned" not in home and "Ongoing epic" in home.split('id="today"')[1]
        assert client.post("/task/99/remind", data={"when": "1h"}).status_code == 404


def test_pinned_old_task_is_in_todays_plan_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Old pinned on:yesterday !pin", "source": "planned"})
        client.post("/capture", data={"text": "Old unpinned on:yesterday", "source": "planned"})
        home = client.get("/").text
        today = home.split('id="today"')[1].split("</section>")[0]
        carried = home.split('id="carried"')[1].split("</section>")[0]
        assert "Old pinned" in today and "Old pinned" not in carried and "Old unpinned" in carried


def test_toast_is_dismissible_and_out_of_flow():
    with signed_in(TestClient(app)) as client:
        r = client.post("/capture", data={"text": "Hello", "source": "planned"})   # follows redirect with ?msg=
        assert 'id="toast"' in r.text and 'class="toast-x"' in r.text and "history.replaceState" in r.text
        css = client.get("/static/style.css").text
        assert ".toast { position: fixed;" in css
        assert 'id="toast"' not in client.get("/").text                 # no msg → no toast


def test_waiting_flow_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "UBONA TO OZ :: SIP trunking !high", "source": "planned"})
        client.post("/task/1/status", data={"status": "in_progress", "next": "/"})
        r = client.post("/task/1/confirmations", data={"what": "Which IVR selection goes to the BOT",
                                                       "waiting_on": "Ubona", "trigger_condition": "after UAT",
                                                       "follow_up_date": date.today().isoformat(), "next": "/"},
                        follow_redirects=False)
        assert r.status_code == 303 and "work+continues" in r.headers["location"]
        home = client.get("/").text
        plan = home.split('id="today"')[1].split("</section>")[0]
        assert "SIP trunking" in plan and "In progress" in plan             # still on today, still in progress
        assert "⏳ Awaiting:</b> Which IVR selection goes to the BOT" in plan  # with the line under it
        panel = home.split('id="waiting"')[1]
        assert "Which IVR selection goes to the BOT" in panel and "follow up now" in panel and "after UAT" in panel
        assert "<b>1</b> to chase" in home and 'class="navcount alert"' in home
        assert "Ubona" in client.get("/waiting").text

        client.post("/confirmation/1/partial", data={"note": "Options 1-2 done", "remaining": "Option 3", "next": "/"})
        assert "Option 3" in client.get("/").text.split('id="waiting"')[1]
        r = client.post("/confirmation/1/partial", data={"note": "", "next": "/"}, follow_redirects=False)
        assert r.status_code in (303, 422)

        client.post("/confirmation/1/resolve", data={"answer": "Option 3 → BOT", "next": "/"})
        home = client.get("/").text
        assert "SIP trunking" in home.split('id="today"')[1] and 'class="cline' not in home
        assert "Option 3 → BOT" in client.get("/waiting").text               # recently confirmed
        assert "Option 3 → BOT" in client.get("/task/1").text
        r = client.post("/confirmation/1/resolve", data={"next": "/"}, follow_redirects=False)
        assert "already+confirmed" in r.headers["location"]

        # blocking: task moves to "Blocked until confirmed", comes back when confirmed
        client.post("/task/1/confirmations", data={"what": "Prod window", "blocking": "1", "next": "/"})
        home = client.get("/").text
        assert "SIP trunking" in home.split('id="blocked"')[1].split("</section>")[0]
        assert "SIP trunking" not in home.split('id="today"')[1].split("</section>")[0]
        client.post("/confirmation/2", data={"what": "Prod window Sat", "blocking": "", "next": "/"})  # edit → unblock
        home = client.get("/").text
        assert 'id="blocked"' not in home and "Prod window Sat" in home
        client.post("/confirmation/2/cancel", data={"next": "/"})
        assert "Prod window" not in client.get("/").text.split('id="waiting"')[1]

        # the edit page can't put a task into 'waiting' by status
        r = client.post("/task/1", data={"title": "x", "plan_date": date.today().isoformat(), "status": "waiting"},
                        follow_redirects=False)
        assert "blocking+confirmation" in r.headers["location"]
        for path in ["/waiting", "/review", "/settings", "/export/csv", "/export/md", "/export/json",
                     "/preview/morning", "/preview/eod", "/history", "/search?q=IVR", "/task/1"]:
            assert client.get(path).status_code == 200, path


def test_attachments_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "SIP trunking", "source": "planned"})
        # update with a file (text optional)
        r = client.post("/task/1/update", data={"text": "", "next": "/"},
                        files=[("files", ("IVR map.pdf", b"%PDF-1.4 test", "application/pdf"))], follow_redirects=False)
        assert r.status_code == 303 and "1+file" in r.headers["location"]
        home = client.get("/").text
        assert "📎 IVR map.pdf" in home and "📎 1" in home
        # confirmation with a file, then confirm with proof
        client.post("/task/1/confirmations", data={"what": "Which IVR → BOT", "next": "/"},
                    files=[("files", ("question.txt", b"q", "text/plain"))])
        client.post("/confirmation/1/resolve", data={"answer": "Option 3", "next": "/"},
                    files=[("files", ("signoff.png", b"\x89PNG", "image/png"))])
        page = client.get("/task/1").text
        assert "question.txt" in page and "signoff.png" in page and 'id="files"' in page
        # task-level upload; empty submit is rejected nicely
        client.post("/task/1/attachments", data={"next": "/task/1"}, files=[("files", ("notes.docx", b"doc", "application/octet-stream"))])
        r = client.post("/task/1/attachments", data={"next": "/"}, follow_redirects=False)
        assert "Choose+a+file" in r.headers["location"]
        # download: pdf inline, html forced to download (never rendered)
        r = client.get("/attachment/1")
        assert r.status_code == 200 and r.content == b"%PDF-1.4 test" and r.headers["content-type"] == "application/pdf"
        assert r.headers["content-disposition"].startswith("inline")
        client.post("/task/1/attachments", data={"next": "/"}, files=[("files", ("evil.html", b"<script>", "text/html"))])
        with db.get_db(1) as c:
            evil = c.execute("SELECT id FROM attachments WHERE filename = 'evil.html'").fetchone()[0]
        r = client.get(f"/attachment/{evil}")
        assert r.headers["content-type"] == "application/octet-stream" and r.headers["content-disposition"].startswith("attachment")
        assert r.headers["x-content-type-options"] == "nosniff"
        assert client.get("/attachment/999").status_code == 404
        client.post(f"/attachment/{evil}/delete", data={"next": "/"})
        assert client.get(f"/attachment/{evil}").status_code == 404
        assert "attachments" in client.get("/export/json").text


def test_remove_wrong_confirmation_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Task A", "source": "planned"})
        client.post("/task/1/confirmations", data={"what": "Wrong thing", "blocking": "1", "next": "/"})
        home = client.get("/").text
        assert "Remove — added by mistake" in home and "Not needed any more" in home   # visible ✕ menu
        r = client.post("/confirmation/1/delete", data={"next": "/"}, follow_redirects=False)
        assert "Removed" in r.headers["location"].replace("+", " ")
        home = client.get("/").text
        assert "Wrong thing" not in home and 'id="blocked"' not in home
        assert "Wrong thing" not in client.get("/task/1").text


def test_pin_update_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Task A", "source": "planned"})
        client.post("/task/1/update", data={"text": "Important: vendor contact is Radhe", "next": "/"})
        for i in range(4):
            client.post("/task/1/update", data={"text": f"step {i}", "next": "/"})
        r = client.post("/update/1/pin", data={"next": "/"}, follow_redirects=False)
        assert "pinned" in r.headers["location"]
        home = client.get("/").text
        assert 'class=" pinned clamp-2"' in home and "Important: vendor contact is Radhe" in home.split("older update")[0]
        assert "📌 Pinned" in client.get("/task/1").text
        r = client.post("/update/1/pin", data={"next": "/"}, follow_redirects=False)
        assert "unpinned" in r.headers["location"]
        assert client.post("/update/99/pin", data={"next": "/"}).status_code == 404


def test_documents_in_one_place():
    with signed_in(TestClient(app)) as client:
        r = client.post("/capture", data={"text": "SIP trunking #ubona", "source": "planned", "next": "/"},
                        files=[("files", ("kickoff.pdf", b"%PDF", "application/pdf"))], follow_redirects=False)
        assert "file" in r.headers["location"]                                   # attached at creation
        client.post("/task/1/update", data={"text": "Shared IVR map", "next": "/"},
                    files=[("files", ("ivr-map.png", b"\x89PNG", "image/png"))])
        client.post("/task/1/confirmations", data={"what": "Which IVR → BOT", "next": "/"},
                    files=[("files", ("question.eml", b"mail", "message/rfc822"))])
        client.post("/capture", data={"text": "Other task", "source": "planned"},
                    files=[("files", ("budget.xlsx", b"x", "application/octet-stream"))])
        home = client.get("/").text
        assert 'class="pop-wrap docs-pop"' in home and "Manage on task page" in home   # per-task list on the row
        page = client.get("/documents").text
        assert "4 documents in 2 tasks" in page
        for name in ("kickoff.pdf", "ivr-map.png", "question.eml", "budget.xlsx"):
            assert name in page
        assert "💬 Shared IVR map" in page and "⏳ Which IVR → BOT" in page and "on the task" in page
        only = client.get("/documents", params={"kind": "image"}).text
        assert "ivr-map.png" in only and "kickoff.pdf" not in only
        found = client.get("/documents", params={"q": "other"}).text
        assert "budget.xlsx" in found and "kickoff.pdf" not in found and "1 of 4" in found
        # a bad file at creation doesn't leave a half-made task
        import workdiary.attachments as att
        old = att.MAX_BYTES; att.MAX_BYTES = 3
        try:
            r = client.post("/capture", data={"text": "Should not exist", "next": "/"},
                            files=[("files", ("big.bin", b"xxxxx", "application/octet-stream"))], follow_redirects=False)
        finally:
            att.MAX_BYTES = old
        assert "%E2%9A%A0" in r.headers["location"] or "⚠" in r.headers["location"]
        assert "Should not exist" not in client.get("/").text


def test_milestones_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Ubona BOT", "source": "planned"})
        r = client.post("/task/1/milestones", data={"text": "Bot development -> SIP trunking -> Testing", "next": "/"},
                        follow_redirects=False)
        assert "3+milestone" in r.headers["location"]
        home = client.get("/").text
        assert "0 of 3" in home and "Next: <b>Bot development</b>" in home and "Mark done" in home
        client.post("/milestone/1/done", data={"done": "1", "next": "/"})
        home = client.get("/").text
        assert "1 of 3" in home and "Next: <b>SIP trunking</b>" in home
        page = client.get("/task/1").text
        assert 'id="milestones"' in page and "Warn" in page and "Remind me" in page
        client.post("/milestone/2/edit", data={"title": "SIP trunk setup", "target_date": "2020-01-01",
                                               "done_date": "", "warn_days": "3", "next": "/"})
        assert "Late: target was" in client.get("/").text
        r = client.post("/milestone/2/remind", data={"at": "2030-01-01T09:30", "note": "ping Ops", "next": "/"},
                        follow_redirects=False)
        assert "reminder+set" in r.headers["location"]
        assert "🔔" in client.get("/").text
        r = client.post("/milestone/2/edit", data={"warn_days": "abc", "next": "/"}, follow_redirects=False)
        assert "%E2%9A%A0" in r.headers["location"] or "⚠" in r.headers["location"]
        client.post("/capture", data={"text": "OZ BOT", "source": "planned"})
        assert "Copy milestones" in client.get("/task/2").text
        client.post("/task/2/milestones/copy", data={"from_task": "1", "next": "/"})
        assert "0 of 3" in client.get("/").text
        client.post("/milestone/3/delete", data={"next": "/"})
        assert "milestones" in client.get("/export/json").text


def test_milestone_order_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Ubona", "source": "planned"})
        client.post("/task/1/milestones", data={"text": "A -> C", "next": "/"})
        home = client.get("/").text
        assert 'class="ms-list ms-sortable"' in home and "Add a milestone right after" in home and "ms-handle" in home
        client.post("/task/1/milestones", data={"text": "B", "after": "1", "next": "/"})
        page = client.get("/task/1").text
        assert page.index('value="A"') < page.index('value="B"') < page.index('value="C"')
        assert "After 1. A" in page and "At the start" in page
        client.post("/task/1/milestones/order", data={"ids": "2,3,1", "next": "/"})
        page = client.get("/task/1").text
        assert page.index('value="C"') < page.index('value="B"') < page.index('value="A"')
        r = client.post("/task/1/milestones/order", data={"ids": "1,2", "next": "/"}, follow_redirects=False)
        assert "%E2%9A%A0" in r.headers["location"] or "⚠" in r.headers["location"]


def test_status_button_and_reminder_note_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Ubona BOT", "source": "planned"})
        home = client.get("/").text
        assert 'class="pill status-btn st-todo"' in home and "Not started yet" in home
        client.post("/task/1/status", data={"status": "in_progress", "next": "/"})
        assert 'class="pill status-btn st-progress"' in client.get("/").text
        r = client.post("/task/1/remind", data={"when": "custom", "custom": "2030-01-01T16:30",
                                                "note": "Send UAT report to Radhe", "next": "/"}, follow_redirects=False)
        assert "reminder+set" in r.headers["location"]
        home = client.get("/").text
        assert 'class="remind-line"' in home and "Send UAT report to Radhe" in home
        r = client.post("/task/1/remind", data={"when": "custom", "custom": "", "next": "/"}, follow_redirects=False)
        assert "Pick+a+date" in r.headers["location"]
        client.post("/task/1/remind", data={"when": "none", "next": "/"})
        assert 'class="remind-line"' not in client.get("/").text
