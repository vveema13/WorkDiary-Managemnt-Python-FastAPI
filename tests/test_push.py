"""Browser notifications (Web Push) and the installable app."""
import pytest
from fastapi.testclient import TestClient

from workdiary import auth, db, digest, notify, push
from workdiary.web import app

from conftest import signed_in

SUB = {"endpoint": "https://push.example.test/abc", "keys": {"p256dh": "BPk3", "auth": "q1w2"}}


def test_app_files_are_public_and_installable():
    with TestClient(app) as client:                      # signed out
        sw = client.get("/sw.js")
        assert sw.status_code == 200 and "showNotification" in sw.text and sw.headers["service-worker-allowed"] == "/"
        m = client.get("/manifest.webmanifest").json()
        assert m["display"] == "standalone" and {i["sizes"] for i in m["icons"]} >= {"192x192", "512x512"}
        assert client.get("/static/icons/icon-192.png").headers["content-type"] == "image/png"
        assert 'rel="manifest"' in client.get("/login").text


def test_subscribe_send_and_cleanup(monkeypatch):
    sent = []
    def fake_webpush(sub, data, **kw):
        sent.append((sub["endpoint"], data, kw["vapid_claims"]))
    monkeypatch.setattr("pywebpush.webpush", fake_webpush)
    with signed_in(TestClient(app)) as client:
        key = client.get("/push/key").json()["key"]
        assert len(key) > 80                              # uncompressed P-256 point, base64url
        r = client.post("/push/subscribe", json={"subscription": SUB}, headers={"user-agent": "Mozilla/5.0 (Macintosh; Mac OS X) Chrome/131 Safari/537"})
        assert r.json() == {"ok": True, "device": "Chrome on Mac"}
        page = client.get("/settings").text
        assert "Chrome on Mac" in page and "<title>Settings · Work Diary</title>" in page and page.count("/push/key") == 1
        r = client.post("/settings/test", data={"channel": "browser"}, follow_redirects=False)
        assert "Test+sent+via+browser" in r.headers["location"]
    endpoint, payload, claims = sent[0]
    assert endpoint == SUB["endpoint"] and "Work Diary test notification" in payload
    assert claims["sub"].startswith("mailto:") and "owner@example.com" not in claims["sub"]   # never a user's address
    with db.get_db(1) as c:
        assert db.get_settings(c)["notify_browser"] == "1"


def test_expired_subscription_is_removed(monkeypatch):
    from pywebpush import WebPushException
    class Gone:
        status_code = 410
    def gone(*a, **k):
        raise WebPushException("gone", response=Gone())
    monkeypatch.setattr("pywebpush.webpush", gone)
    with db.get_db(1) as c:
        push.subscribe(c, SUB, "Chrome on Mac")
    with pytest.raises(RuntimeError):
        push.send_to_user(1, "t", "b")
    with db.get_db(1) as c:
        assert push.devices(c) == []


def test_subscriptions_are_per_person(monkeypatch):
    with db.get_db() as c:
        asha = auth.create_user(c, "asha@example.com", "Asha", "asha-pass-1")
        auth.approve(c, asha, 1)
    with db.get_db(1) as c:
        push.subscribe(c, SUB, "owner browser")
    with db.get_db(asha) as c:
        assert push.devices(c) == []
        push.remove_device(c, 1)                          # not hers: nothing happens
        push.unsubscribe(c, SUB["endpoint"])
    with db.get_db(1) as c:
        assert len(push.devices(c)) == 1
    with pytest.raises(RuntimeError, match="No browser"):
        push.send_to_user(asha, "t", "b")
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as client:
        assert client.post("/push/device/1/delete", follow_redirects=False).status_code == 303
    with db.get_db(1) as c:
        assert len(push.devices(c)) == 1


def test_browser_is_a_normal_channel(monkeypatch):
    got = []
    monkeypatch.setattr(push, "send_to_user", lambda uid, title, body, url="/", tag="": got.append((uid, title, url)) or 1)
    with db.get_db(1) as c:
        db.set_settings(c, {"notify_browser": "1"})
        s = db.get_settings(c)
    res = notify.send(digest.test_message(), s)
    assert res == {"browser": None} and got[0][0] == 1 and got[0][2] == "/"


def test_bad_subscription_rejected():
    with signed_in(TestClient(app)) as client:
        r = client.post("/push/subscribe", json={"subscription": {"endpoint": "http://insecure"}})
        assert r.status_code == 400
