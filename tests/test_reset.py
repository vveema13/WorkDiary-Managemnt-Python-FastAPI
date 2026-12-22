"""Forgot password."""
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from workdiary import auth, db, notify
from workdiary import web
from workdiary.web import app

from conftest import signed_in


def _sync(monkeypatch):
    monkeypatch.setattr(web, "_in_background", lambda fn, *a: fn(*a))


def test_reset_by_email(monkeypatch):
    _sync(monkeypatch)
    sent = []
    monkeypatch.setattr(notify, "smtp_configured", lambda: True)
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None:
                        sent.append((msg, settings, channels)) or {c: None for c in channels or []})
    client = TestClient(app)
    with signed_in(TestClient(app)) as other:            # an old session that must end after the reset
        assert other.get("/").status_code == 200
        page = client.post("/forgot", data={"email": "OWNER@example.com"}).text
        assert "Check your email" in page
        msg, settings, channels = sent[-1]
        assert channels == ["email"] and settings == {"_account_email": "owner@example.com"}
        assert msg.link.startswith("http") and "/reset/" in msg.link
        token = msg.link.rsplit("/", 1)[1]
        r = client.get(f"/reset/{token}")
        assert "Choose a new password" in r.text and r.headers["referrer-policy"] == "same-origin"
        assert "at least 8" in client.post(f"/reset/{token}", data={"password": "short", "confirm": "short"}).text
        r = client.post(f"/reset/{token}", data={"password": "brand-new-pass", "confirm": "brand-new-pass"},
                        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},   # like a browser
                        follow_redirects=False)
        assert r.headers["location"].startswith("/login") and "Password+changed" in r.headers["location"]
        assert other.get("/", follow_redirects=False).status_code in (302, 303, 307)   # signed out everywhere
    assert "doesn't work" in client.get(f"/reset/{token}").text                         # one-time
    assert "doesn't work" in client.post(f"/reset/{token}", data={"password": "x" * 9, "confirm": "x" * 9}).text
    with signed_in(TestClient(app), "owner@example.com", "brand-new-pass") as c2:
        assert c2.get("/").status_code == 200


def test_unknown_email_same_answer_and_no_send(monkeypatch):
    _sync(monkeypatch)
    sent = []
    monkeypatch.setattr(notify, "send", lambda *a, **k: sent.append(a) or {})
    page = TestClient(app).post("/forgot", data={"email": "nobody@example.com"}).text
    assert "Check your email" in page and "nobody@example.com" in page and not sent


def test_no_email_tells_admins(monkeypatch):
    _sync(monkeypatch)
    sent = []
    monkeypatch.setattr(notify, "smtp_configured", lambda: False)
    monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append((msg, settings)) or {})
    with db.get_db() as c:
        asha = auth.create_user(c, "asha@example.com", "Asha", "asha-pass-1")
        auth.approve(c, asha, 1)
    TestClient(app).post("/forgot", data={"email": "asha@example.com"})
    assert len(sent) == 1 and "Asha forgot" in sent[0][0].title and str(sent[0][1]["_uid"]) == "1"
    assert "/reset/" not in (sent[0][0].link or "") and "/reset/" not in sent[0][0].summary   # admins never get the link


def test_expired_pending_and_throttle(conn):
    with db.get_db() as c:
        pend = auth.create_user(c, "pend@example.com", "Pend", "pend-pass-1")
        assert auth.request_reset(c, "pend@example.com") is None               # not approved yet
        u, token = auth.request_reset(c, "owner@example.com", "1.2.3.4")
        _, token2 = auth.request_reset(c, "owner@example.com", "1.2.3.4")
        assert auth.reset_user(c, token) is None and auth.reset_user(c, token2)  # a new link cancels the old one
        c.execute("UPDATE password_resets SET expires_at = ?", ((datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),))
        assert auth.reset_user(c, token2) is None                               # expired
        assert auth.request_reset(c, "owner@example.com", "1.2.3.4") is not None
        assert auth.request_reset(c, "owner@example.com", "1.2.3.4") is None    # 4th within 15 min: throttled


def test_login_links_to_forgot():
    assert 'href="/forgot"' in TestClient(app).get("/login").text
