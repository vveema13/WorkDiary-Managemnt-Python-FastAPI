"""Users, passwords, sessions, approval.

- Passwords: scrypt (stdlib), per-user random salt, constant-time compare.
- Sessions: random token in an HttpOnly cookie; only its SHA-256 is stored, so a leaked DB can't sign anyone in.
- Registration creates a 'pending' user. An admin approves (→ active) or rejects it. Only active users sign in.
- The first user (created by `wd admin create` or the one-time /setup page) is the super admin and takes over
  every task, note and setting that existed before multi-user.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta

from . import db

SESSION_DAYS = 30
MIN_PASSWORD = 8
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_N, _R, _P = 2 ** 14, 8, 1


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, h = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(h) // 2)
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))   # so "no such user" takes as long as "wrong password"


def check_password_rules(password: str, confirm: str | None = None) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters")
    if confirm is not None and password != confirm:
        raise ValueError("The two passwords don't match")


def _clean_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not _EMAIL.match(email) or len(email) > 200:
        raise ValueError("Enter a valid email address")
    return email


# --------------------------------------------------------------------------- users

def count_users(c) -> int:
    return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def get_user(c, user_id: int) -> dict | None:
    r = c.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(r) if r else None


def by_email(c, email: str) -> dict | None:
    r = c.execute("SELECT * FROM users WHERE email = ?", ((email or "").strip().lower(),)).fetchone()
    return dict(r) if r else None


def list_users(c) -> list[dict]:
    order = "CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 WHEN 'disabled' THEN 2 ELSE 3 END"
    return [dict(r) for r in c.execute(
        f"SELECT u.*, (SELECT COUNT(*) FROM tasks t WHERE t.user_id = u.id) AS task_count "
        f"FROM users u ORDER BY {order}, u.created_at")]


def active_users(c) -> list[dict]:
    return [dict(r) for r in c.execute("SELECT * FROM users WHERE status = 'active' ORDER BY id")]


def admins(c) -> list[dict]:
    return [dict(r) for r in c.execute("SELECT * FROM users WHERE role = 'admin' AND status = 'active' ORDER BY id")]


def create_user(c, email: str, name: str, password: str, *, role: str = "user", status: str = "pending",
                confirm: str | None = None) -> int:
    email = _clean_email(email)
    name = (name or "").strip()[:80]
    if not name:
        raise ValueError("Enter your name")
    check_password_rules(password, confirm)
    if by_email(c, email):
        raise ValueError("An account with this email already exists")
    cur = c.execute("INSERT INTO users(email, name, password_hash, role, status, created_at) VALUES (?,?,?,?,?,?)",
                    (email, name, hash_password(password), role, status, _now()))
    uid = cur.lastrowid
    c.executemany("INSERT OR IGNORE INTO user_settings(user_id, key, value) VALUES (?,?,?)",
                  [(uid, k, v) for k, v in db.NEW_USER_SETTINGS.items()])
    return uid


def create_first_admin(c, email: str, name: str, password: str, confirm: str | None = None) -> int:
    """The super admin. Only allowed while there are no users; takes over all pre-existing data."""
    if count_users(c):
        raise ValueError("Setup is already done; sign in instead")
    uid = create_user(c, email, name, password, role="admin", status="active", confirm=confirm)
    claim_existing_data(c, uid)
    return uid


def claim_existing_data(c, uid: int) -> dict:
    """Give everything from the single-user days to `uid`, and carry over their old settings + .env targets."""
    moved = {
        "tasks": c.execute("UPDATE tasks SET user_id = ? WHERE user_id IS NULL", (uid,)).rowcount,
        "notes": c.execute("UPDATE day_entries SET user_id = ? WHERE user_id IS NULL", (uid,)).rowcount,
    }
    c.execute("UPDATE reminder_log SET user_id = ? WHERE user_id IS NULL", (uid,))
    old = {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM settings")}
    old = {k: v for k, v in old.items() if k in db.DEFAULT_SETTINGS}
    for key, env in (("email_to", "EMAIL_TO"), ("teams_webhook", "TEAMS_WEBHOOK_URL")):
        value = (os.getenv(env) or "").strip()
        if not old.get(key) and value and "@example.com" not in value:   # skip the .env.example placeholder
            old[key] = value                         # where single-user notifications used to go (.env)
    c.executemany("INSERT INTO user_settings(user_id, key, value) VALUES (?,?,?) "
                  "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                  [(uid, k, v) for k, v in old.items()])
    return moved


def _require_user(c, user_id: int) -> dict:
    u = get_user(c, user_id)
    if not u:
        raise LookupError("User not found")
    return u


def _set_status(c, user_id: int, status: str, by: int) -> dict:
    u = _require_user(c, user_id)
    c.execute("UPDATE users SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
              (status, _now(), by, user_id))
    if status != "active":
        c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return u


def _guard_last_admin(c, user_id: int, by: int) -> None:
    if user_id == by:
        raise ValueError("You can't do that to your own account")
    u = _require_user(c, user_id)
    if u["role"] == "admin" and u["status"] == "active" and len(admins(c)) <= 1:
        raise ValueError("There must always be at least one active admin")


def approve(c, user_id: int, by: int) -> dict:
    u = _require_user(c, user_id)
    if u["status"] not in ("pending", "rejected", "disabled"):
        raise ValueError(f"{u['name']} is already active")
    return _set_status(c, user_id, "active", by)


def reject(c, user_id: int, by: int) -> dict:
    u = _require_user(c, user_id)
    if u["status"] != "pending":
        raise ValueError("Only a pending registration can be rejected")
    return _set_status(c, user_id, "rejected", by)


def disable(c, user_id: int, by: int) -> dict:
    _guard_last_admin(c, user_id, by)
    return _set_status(c, user_id, "disabled", by)


def delete_registration(c, user_id: int, by: int) -> dict:
    """Remove a pending/rejected sign-up (they have no diary yet). Active accounts can only be disabled."""
    u = _require_user(c, user_id)
    if u["status"] not in ("pending", "rejected"):
        raise ValueError("Only pending or rejected registrations can be deleted; disable active accounts instead")
    if c.execute("SELECT 1 FROM tasks WHERE user_id = ? LIMIT 1", (user_id,)).fetchone():
        raise ValueError("This account has tasks; disable it instead")
    c.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return u


def set_role(c, user_id: int, role: str, by: int) -> dict:
    if role not in ("admin", "user"):
        raise ValueError("Unknown role")
    u = _require_user(c, user_id)
    if role == "user":
        _guard_last_admin(c, user_id, by)
    elif u["status"] != "active":
        raise ValueError("Approve the account before making it an admin")
    c.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    return u


def set_password(c, user_id: int, new: str, confirm: str | None = None, *, keep_session: str | None = None) -> None:
    """Change a password and sign the account out everywhere (except the session doing the change)."""
    check_password_rules(new, confirm)
    _require_user(c, user_id)
    c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new), user_id))
    keep = _token_hash(keep_session) if keep_session else ""
    c.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep))


def change_own_password(c, user_id: int, current: str, new: str, confirm: str, token: str | None) -> None:
    u = _require_user(c, user_id)
    if not verify_password(current, u["password_hash"]):
        raise ValueError("Your current password is not right")
    set_password(c, user_id, new, confirm, keep_session=token)


def rename(c, user_id: int, name: str) -> None:
    name = (name or "").strip()[:80]
    if not name:
        raise ValueError("Name can't be empty")
    c.execute("UPDATE users SET name = ? WHERE id = ?", (name, user_id))


# --------------------------------------------------------------------------- sign-in throttle

class _Throttle:
    """At most LIMIT failed sign-ins per email and per client address in WINDOW seconds (in memory)."""
    LIMIT, WINDOW = 8, 15 * 60

    def __init__(self):
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        xs = [t for t in self._fails.get(key, []) if now - t < self.WINDOW]
        self._fails[key] = xs
        return xs

    def blocked(self, *keys: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return any(len(self._recent(k, now)) >= self.LIMIT for k in keys)

    def fail(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                self._recent(k, now).append(now)

    def clear(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)


throttle = _Throttle()

_STATUS_MSG = {
    "pending": "Your registration is waiting for an admin to approve it. You can sign in once it's approved.",
    "rejected": "Your registration was not approved. Contact the admin if you think this is a mistake.",
    "disabled": "This account is disabled. Contact the admin.",
}


def authenticate(c, email: str, password: str, client: str = "") -> dict:
    """Returns the active user, or raises ValueError with a message safe to show."""
    keys = (f"e:{(email or '').strip().lower()}", f"ip:{client}")
    if throttle.blocked(*keys):
        raise ValueError("Too many wrong attempts. Wait 15 minutes and try again.")
    u = by_email(c, email)
    if not verify_password(password or "", u["password_hash"] if u else _DUMMY_HASH) or not u:
        throttle.fail(*keys)
        raise ValueError("Email or password is not right")
    throttle.clear(keys[0])
    if u["status"] != "active":
        raise ValueError(_STATUS_MSG[u["status"]])
    c.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_now(), u["id"]))
    return u


# --------------------------------------------------------------------------- forgot password

RESET_MINUTES = 60
reset_throttle = _Throttle()
reset_throttle.LIMIT = 3          # requests per email / per client address in 15 minutes


def request_reset(c, email: str, client: str = "") -> tuple[dict, str] | None:
    """Make a one-time reset link token for an active account. None if there's no such account (the caller shows
    the same message either way, so nobody can probe which emails have accounts) or too many requests."""
    keys = (f"e:{(email or '').strip().lower()}", f"ip:{client}")
    if reset_throttle.blocked(*keys):
        return None
    reset_throttle.fail(*keys)
    u = by_email(c, email or "")
    if not u or u["status"] != "active":
        return None
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    c.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL", (_now(), u["id"]))
    c.execute("INSERT INTO password_resets(token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
              (_token_hash(token), u["id"], _now(),
               (now + timedelta(minutes=RESET_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")))
    c.execute("DELETE FROM password_resets WHERE expires_at < ?", ((now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S"),))
    return u, token


def reset_user(c, token: str) -> dict | None:
    """The account a reset link belongs to, if the link is still valid."""
    if not token:
        return None
    r = c.execute("SELECT r.user_id FROM password_resets r WHERE r.token_hash = ? AND r.used_at IS NULL "
                  "AND r.expires_at > ?", (_token_hash(token), _now())).fetchone()
    u = get_user(c, r["user_id"]) if r else None
    return u if u and u["status"] == "active" else None


def finish_reset(c, token: str, new: str, confirm: str) -> dict:
    u = reset_user(c, token)
    if not u:
        raise LookupError("This reset link has expired or was already used. Ask for a new one.")
    set_password(c, u["id"], new, confirm)            # also signs the account out everywhere
    c.execute("UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL", (_now(), u["id"]))
    throttle.clear(f"e:{u['email']}")
    return u


# --------------------------------------------------------------------------- sessions

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_session(c, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    c.execute("INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?,?,?,?)",
              (_token_hash(token), user_id, now.strftime("%Y-%m-%d %H:%M:%S"),
               (now + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")))
    c.execute("DELETE FROM sessions WHERE expires_at < ?", (now.strftime("%Y-%m-%d %H:%M:%S"),))
    return token


def session_user(c, token: str | None) -> dict | None:
    """The active user behind a session cookie, or None."""
    if not token or len(token) > 100:
        return None
    r = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                  "WHERE s.token_hash = ? AND s.expires_at > ? AND u.status = 'active'",
                  (_token_hash(token), _now())).fetchone()
    return dict(r) if r else None


def end_session(c, token: str | None) -> None:
    if token:
        c.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


def pending_count(c) -> int:
    return c.execute("SELECT COUNT(*) FROM users WHERE status = 'pending'").fetchone()[0]


def owner_for_cli(c, email: str | None = None) -> dict:
    """Which account the `wd` command line works on: WD_USER (email) if set, else the first admin."""
    email = email or os.getenv("WD_USER")
    if email:
        u = by_email(c, email)
        if not u or u["status"] != "active":
            raise LookupError(f"No active account for {email}")
        return u
    a = admins(c)
    if not a:
        raise LookupError("No users yet. Create the admin first:  wd admin create")
    return a[0]
