import pytest

from workdiary import auth, config, db, scheduler

OWNER = {"email": "owner@example.com", "name": "Owner", "password": "owner-pass-1"}


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    """Every test gets a fresh database with one active admin (user 1) who owns everything created."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(config, "VAPID_KEY_PATH", tmp_path / "vapid_private.pem")
    monkeypatch.setenv("WORKDIARY_NO_SCHEDULER", "1")
    for var in ("WD_USER", "EMAIL_TO", "TEAMS_WEBHOOK_URL", "EMAIL_WEBHOOK_URL", "SMTP_USER"):
        monkeypatch.delenv(var, raising=False)        # never reach real inboxes / Teams from tests
    db.init_db()
    with db.get_db() as c:
        assert auth.create_first_admin(c, OWNER["email"], OWNER["name"], OWNER["password"]) == 1
    with db.get_db(1) as c:
        db.set_settings(c, {"notify_email": "0", "notify_teams": "0", "notify_macos": "0"})
    scheduler._tried.clear()
    auth.throttle._fails.clear()
    auth.reset_throttle._fails.clear()
    yield


@pytest.fixture
def conn():
    with db.get_db(1) as c:
        yield c


def signed_in(client, email=OWNER["email"], password=OWNER["password"]):
    """Sign a TestClient in; returns it (use as `with signed_in(TestClient(app)) as client:`)."""
    r = client.post("/login", data={"email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    return client
