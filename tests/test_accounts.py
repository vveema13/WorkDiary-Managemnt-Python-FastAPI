"""Multi-user: sign-in, registration + approval, private diaries, admin rules, per-user reminders."""
import io
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from workdiary import auth, db, notify, scheduler, tasks, web
from workdiary.web import app

from conftest import OWNER, signed_in


def _register(client, email="asha@example.com", name="Asha", pw="asha-pass-1"):
    return client.post("/register", data={"name": name, "email": email, "password": pw, "confirm": pw})


def _second_user(email="asha@example.com", pw="asha-pass-1") -> int:
    with db.get_db() as c:
        uid = auth.create_user(c, email, "Asha", pw)
        auth.approve(c, uid, 1)
    return uid


def test_signed_out_visitors_only_see_sign_in():
    with TestClient(app) as client:
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        r = client.get("/task/1?x=1", follow_redirects=False)
        assert r.headers["location"].startswith("/login?next=%2Ftask%2F1")
        assert client.post("/capture", data={"text": "x"}, follow_redirects=False).headers["location"] == "/login"
        assert client.get("/static/style.css").status_code == 200
        page = client.get("/login")
        assert page.status_code == 200 and "Sign in" in page.text and "Create an account" in page.text
        assert page.headers["x-frame-options"] == "DENY"


def test_registration_needs_admin_approval():
    with TestClient(app) as client:
        r = _register(client)
        assert "Registration sent" in r.text
        assert "Passwords" not in r.text
        bad = client.post("/login", data={"email": "asha@example.com", "password": "asha-pass-1"})
        assert "waiting for an admin to approve" in bad.text
        assert "already exists" in _register(client).text
        assert "at least 8" in _register(client, email="b@example.com", pw="short").text
    with signed_in(TestClient(app)) as admin:
        page = admin.get("/admin/users").text
        assert "Waiting for approval" in page and "asha@example.com" in page
        assert 'class="navcount alert"' in admin.get("/").text          # badge in the header
        r = admin.post("/admin/users/2/approve", follow_redirects=False)
        assert "Asha+approved" in r.headers["location"]
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as asha:
        home = asha.get("/")
        assert home.status_code == 200 and "Asha" in home.text
        assert asha.get("/admin/users").status_code == 403              # not an admin
        assert asha.post("/admin/users/1/disable").status_code == 403


def test_diaries_are_private():
    _second_user()
    with signed_in(TestClient(app)) as owner:
        owner.post("/capture", data={"text": "Owner secret plan #private"})
        owner.post("/task/1/update", data={"text": "secret update"})
        owner.post("/task/1/milestones", data={"text": "Secret step"})
        owner.post("/task/1/attachments", files={"files": ("secret.txt", io.BytesIO(b"top secret"), "text/plain")})
        owner.post("/task/1/confirmations", data={"what": "secret confirm", "waiting_on": "Ravi"})
        owner.post("/notes", data={"day": date.today().isoformat(), "notes": "owner diary note"})
        assert "Owner secret plan" in owner.get("/").text
    with db.get_db(1) as c:
        upd = tasks.get_updates(c, 1)[0]["id"]
        ms = c.execute("SELECT id FROM milestones").fetchone()[0]
        cf = c.execute("SELECT id FROM confirmations").fetchone()[0]
        att = c.execute("SELECT id FROM attachments").fetchone()[0]
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as asha:
        for path in ["/", "/waiting", "/documents", "/history", "/review", "/search?q=secret",
                     "/search?q=%23private", "/export/json", "/export/csv", "/export/md"]:
            body = asha.get(path).text
            for leak in ("Owner secret plan", "secret update", "Secret step", "secret.txt", "secret confirm",
                         "owner diary note", "Ravi"):
                assert leak not in body, (path, leak)
        assert asha.get("/task/1").status_code == 404
        assert asha.get(f"/attachment/{att}").status_code == 404
        for path in ["/task/1/status", f"/update/{upd}/pin", f"/milestone/{ms}/done", f"/confirmation/{cf}/delete",
                     f"/attachment/{att}/delete", "/task/1/delete", "/task/1/milestones/copy"]:
            r = asha.post(path, data={"status": "done", "from_task": "1", "next": "/"}, follow_redirects=False)
            assert r.status_code == 404, path
        asha.post("/capture", data={"text": "Asha's own task"})
        assert "Asha&#39;s own task" in asha.get("/").text or "Asha's own task" in asha.get("/").text
        assert asha.post("/backup").status_code == 403                  # whole-database backup is admin only
    with db.get_db(1) as c:                                             # nothing of the owner's was touched
        t = tasks.get_task(c, 1)
        assert t["status"] != "done" and t["title"] == "Owner secret plan"
        assert len(tasks.get_updates(c, 1)) >= 1
    with signed_in(TestClient(app)) as owner:
        assert "Asha" not in owner.get("/").text


def test_no_user_no_data():
    with db.get_db() as c:
        with pytest.raises(PermissionError):
            tasks.day_view(c)
        with pytest.raises(PermissionError):
            tasks.add_task(c, "orphan")


def test_disable_and_password_reset_sign_people_out():
    _second_user()
    asha = signed_in(TestClient(app), "asha@example.com", "asha-pass-1")
    assert asha.get("/", follow_redirects=False).status_code == 200
    with signed_in(TestClient(app)) as admin:
        assert "disabled" in admin.post("/admin/users/2/disable", follow_redirects=False).headers["location"]
        assert asha.get("/", follow_redirects=False).status_code == 303             # signed out
        assert "disabled" in asha.post("/login", data={"email": "asha@example.com", "password": "asha-pass-1"}).text
        admin.post("/admin/users/2/enable")
        admin.post("/admin/users/2/password", data={"new_password": "brand-new-9"})
    assert "not right" in asha.post("/login", data={"email": "asha@example.com", "password": "asha-pass-1"}).text
    signed_in(asha, "asha@example.com", "brand-new-9")
    r = asha.post("/account/password", data={"current": "brand-new-9", "new": "asha-own-77", "confirm": "asha-own-77"},
                  follow_redirects=False)
    assert "Password+changed" in r.headers["location"]
    assert asha.get("/", follow_redirects=False).status_code == 200                 # this browser stays signed in
    asha.post("/logout")
    assert asha.get("/", follow_redirects=False).status_code == 303


def test_admin_rules():
    _second_user()
    with db.get_db() as c:
        with pytest.raises(ValueError, match="your own account"):
            auth.disable(c, 1, 1)
        auth.set_role(c, 2, "admin", 1)
        auth.set_role(c, 2, "user", 1)
        with pytest.raises(ValueError, match="your own account"):
            auth.set_role(c, 1, "user", 1)
        with pytest.raises(ValueError, match="Only pending"):
            auth.delete_registration(c, 2, 1)
        with pytest.raises(ValueError, match="already done"):
            auth.create_first_admin(c, "x@example.com", "X", "password-1")
        stored = c.execute("SELECT password_hash FROM users WHERE id = 1").fetchone()[0]
        assert stored.startswith("scrypt$") and OWNER["password"] not in stored
        assert c.execute("SELECT COUNT(*) FROM sessions WHERE token_hash LIKE '%-%'").fetchone()[0] == 0


def test_wrong_passwords_are_throttled():
    with TestClient(app) as client:
        for _ in range(auth.throttle.LIMIT):
            assert "not right" in client.post("/login", data={"email": OWNER["email"], "password": "nope"}).text
        r = client.post("/login", data={"email": OWNER["email"], "password": OWNER["password"]})
        assert "Too many wrong attempts" in r.text


def test_forms_from_other_sites_are_blocked():
    with signed_in(TestClient(app)) as client:
        r = client.post("/capture", data={"text": "evil"}, headers={"origin": "https://evil.example"})
        assert r.status_code == 403
        r = client.post("/capture", data={"text": "fine"}, headers={"origin": "http://testserver"},
                        follow_redirects=False)
        assert r.status_code == 303


def test_first_run_setup_claims_existing_diary(tmp_path, monkeypatch):
    with db.get_db() as c:                       # back to "single-user days": no accounts, one old task
        c.execute("DELETE FROM user_settings"); c.execute("DELETE FROM sessions"); c.execute("DELETE FROM users")
        c.execute("INSERT INTO tasks(title, plan_date, original_date, created_at, updated_at) "
                  "VALUES ('old task', '2026-12-01', '2026-12-01', '2026-12-01 09:00:00', '2026-12-01 09:00:00')")
        c.execute("INSERT INTO settings(key, value) VALUES ('morning_time', '08:15') "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", "https://example.invalid/hook")
    with TestClient(app) as client:
        assert client.get("/", follow_redirects=False).headers["location"] == "/setup"
        assert client.get("/login", follow_redirects=False).headers["location"] == "/setup"
        assert "only be created on the server itself" in client.get("/setup").text   # TestClient is not local
        assert client.post("/setup", data={"name": "Boss", "email": "boss@example.com", "password": "boss-pass-1",
                                           "confirm": "boss-pass-1"}).status_code == 403
        monkeypatch.setattr(web, "_is_local", lambda host: True)
        r = client.post("/setup", data={"name": "Boss", "email": "boss@example.com", "password": "boss-pass-1",
                                         "confirm": "boss-pass-1"}, follow_redirects=False)
        assert r.status_code == 303 and "Welcome" in r.headers["location"]
        assert "old task" in client.get("/?d=2026-12-01").text
        assert client.get("/setup", follow_redirects=False).headers["location"] == "/login"
    with db.get_db() as c:
        boss = auth.by_email(c, "boss@example.com")
        assert boss["role"] == "admin" and boss["status"] == "active"
    with db.get_db(boss["id"]) as c:
        s = db.get_settings(c)
        assert s["morning_time"] == "08:15" and s["teams_webhook"] == "https://example.invalid/hook"


def test_each_person_gets_their_own_reminders(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append((msg, settings)) or {"email": None})
    asha = _second_user()
    with db.get_db(1) as c:
        db.set_settings(c, {"notify_email": "1", "email_to": "owner-inbox@example.com", "morning_time": "09:00"})
        tasks.add_task(c, "Owner task", remind_at=f"{date.today().isoformat()} 08:00")
    with db.get_db(asha) as c:
        db.set_settings(c, {"notify_email": "1", "morning_time": "10:00"})
        tasks.add_task(c, "Asha task", remind_at=f"{date.today().isoformat()} 08:00")
    noon = datetime.combine(date.today(), datetime.min.time()).replace(hour=12)
    assert scheduler.run_task_reminders(noon) == 2
    who = {m.title: s for m, s in sent}
    assert who["⏰ Owner task"]["email_to"] == "owner-inbox@example.com"
    assert who["⏰ Asha task"]["_account_email"] == "asha@example.com"          # blank email_to = sign-in email
    sent.clear()
    monday = date(2026, 12, 21)
    scheduler.run_schedules(datetime.combine(monday, datetime.min.time()).replace(hour=9, minute=30))
    assert [m.kind for m, _ in sent] == ["morning"] and sent[0][1]["_account_email"] == OWNER["email"]
    scheduler.run_schedules(datetime.combine(monday, datetime.min.time()).replace(hour=10, minute=5))
    assert [s["_account_email"] for m, s in sent if m.kind == "morning"] == [OWNER["email"], "asha@example.com"]


def test_settings_targets_are_per_person():
    _second_user()
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as asha:
        page = asha.get("/settings").text
        assert "macOS notification" not in page and 'placeholder="asha@example.com"' in page
        r = asha.post("/settings", data={"morning_time": "09:00", "eod_time": "18:00", "due_alert_time": "11:00",
                                         "plan_cutoff": "11:00", "workdays": ["mon"], "email_to": "a@x.example",
                                         "teams_webhook": "https://hook.example/1", "notify_macos": "1"},
                      follow_redirects=False)
        assert "Settings+saved" in r.headers["location"]
        page = asha.get("/settings").text
        assert "https://hook.example/1" not in page and "saved. Paste a new link" in page
        r = asha.post("/settings", data={"morning_time": "09:00", "eod_time": "18:00", "due_alert_time": "11:00",
                                         "plan_cutoff": "11:00", "workdays": ["mon"], "teams_webhook": "http://plain"},
                      follow_redirects=False)
        assert "https" in r.headers["location"]
    with db.get_db(2) as c:
        s = db.get_settings(c)
        assert s["teams_webhook"] == "https://hook.example/1" and s["notify_macos"] == "0"
    with db.get_db(1) as c:
        assert db.get_settings(c)["email_to"] == ""
