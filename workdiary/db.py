"""SQLite storage: schema, connections, settings."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from . import config

TASKS_DDL = """
CREATE TABLE IF NOT EXISTS tasks (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id       INTEGER REFERENCES users(id),       -- owner; every query is scoped to the signed-in user
  title         TEXT NOT NULL,
  description   TEXT NOT NULL DEFAULT '',
  priority      TEXT NOT NULL DEFAULT 'medium' CHECK (priority IN ('high','medium','low')),
  status        TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','in_progress','waiting','on_hold','done','dropped')),
  tags          TEXT NOT NULL DEFAULT '',           -- comma-separated, lowercase, sorted
  source        TEXT NOT NULL DEFAULT 'planned' CHECK (source IN ('planned','unplanned')),
  plan_date     TEXT NOT NULL,                      -- YYYY-MM-DD: the day the task currently sits on
  original_date TEXT NOT NULL,                      -- first day it was planned for
  carry_count   INTEGER NOT NULL DEFAULT 0,         -- times moved to a later day
  pinned        INTEGER NOT NULL DEFAULT 0,         -- 1 = always at the top of Today until done
  due_date      TEXT,                               -- YYYY-MM-DD (optional)
  remind_at     TEXT,                               -- 'YYYY-MM-DD HH:MM' local (optional)
  remind_note   TEXT,                               -- what to do when the reminder fires (optional)
  reminded_at   TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  completed_at  TEXT,
  next_step     TEXT NOT NULL DEFAULT '',           -- the very next action (shown under the task)
  recurrence_id INTEGER                             -- set on copies of a repeating task (recurrences.id)
);
"""
# status 'waiting' = the task is BLOCKED until an open blocking confirmation is resolved.
# A task that just has something pending confirmation keeps its normal status (see `confirmations`).
# status 'on_hold' = paused on purpose: off the daily plan (not carried forward or overdue) until resumed.

DAY_ENTRIES_DDL = """
CREATE TABLE IF NOT EXISTS day_entries (
  user_id    INTEGER REFERENCES users(id),
  date       TEXT NOT NULL,
  notes      TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (user_id, date)
);
"""

USERS_DDL = """
-- People. Registration creates a 'pending' user; an admin approves it ('active').
CREATE TABLE IF NOT EXISTS users (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
  name          TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  role          TEXT NOT NULL DEFAULT 'user'    CHECK (role IN ('admin','user')),
  status        TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','active','rejected','disabled')),
  created_at    TEXT NOT NULL,
  decided_at    TEXT,                 -- approved / rejected / disabled at
  decided_by    INTEGER REFERENCES users(id),
  last_login_at TEXT
);
-- Signed-in browsers. Only a hash of the cookie token is stored.
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
-- "Forgot password" links: one-time, 1 hour. Only the sha256 of the token is stored.
CREATE TABLE IF NOT EXISTS password_resets (
  token_hash TEXT PRIMARY KEY,
  user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at    TEXT
);
-- Repeating tasks: when a task comes back. Each copy is a normal task with tasks.recurrence_id = id.
CREATE TABLE IF NOT EXISTS recurrences (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  rule       TEXT NOT NULL,             -- daily | weekdays | weekly:mon,thu | monthly:15 | monthly:last
  start_date TEXT NOT NULL,
  until      TEXT,
  active     INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
-- Time tracking: one row per stretch of work on a task. Running timer = ended_at NULL.
CREATE TABLE IF NOT EXISTS time_entries (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  started_at TEXT NOT NULL,
  ended_at   TEXT,
  minutes    INTEGER,
  note       TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_time_task ON time_entries(task_id);
CREATE INDEX IF NOT EXISTS idx_time_open ON time_entries(ended_at) WHERE ended_at IS NULL;
-- Task templates: a saved task (+ milestone names, one per line) to start new tasks from.
CREATE TABLE IF NOT EXISTS task_templates (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name        TEXT NOT NULL,
  title       TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  priority    TEXT NOT NULL DEFAULT 'medium',
  tags        TEXT NOT NULL DEFAULT '',
  milestones  TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL
);
-- Browsers that agreed to show notifications (Web Push). One row per browser/device.
CREATE TABLE IF NOT EXISTS push_subscriptions (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  endpoint   TEXT NOT NULL UNIQUE,
  p256dh     TEXT NOT NULL,
  auth       TEXT NOT NULL,
  device     TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  last_ok_at TEXT,
  last_error TEXT
);
-- Each person's own preferences (schedule, channels, where to send).
CREATE TABLE IF NOT EXISTS user_settings (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  key     TEXT NOT NULL,
  value   TEXT NOT NULL,
  PRIMARY KEY (user_id, key)
);
"""

SCHEMA = USERS_DDL + TASKS_DDL + DAY_ENTRIES_DDL + """
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id, plan_date);
CREATE INDEX IF NOT EXISTS idx_tasks_plan ON tasks(plan_date, status);
CREATE INDEX IF NOT EXISTS idx_tasks_due  ON tasks(due_date, status);

-- Audit trail: lets past days show what was moved out of them, and feeds stats.
CREATE TABLE IF NOT EXISTS task_events (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id   INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  at        TEXT NOT NULL,
  kind      TEXT NOT NULL,   -- created|rolled|rescheduled|pending|in_progress|done|dropped
  from_date TEXT,
  to_date   TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id);
CREATE INDEX IF NOT EXISTS idx_events_from ON task_events(from_date);

-- Progress updates on a task (newest one is shown under the task).
CREATE TABLE IF NOT EXISTS task_updates (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  at      TEXT NOT NULL,
  text    TEXT NOT NULL,
  pinned  INTEGER NOT NULL DEFAULT 0   -- pinned updates always show under the task
);
CREATE INDEX IF NOT EXISTS idx_updates_task ON task_updates(task_id, id);

-- Things a task is waiting to have confirmed by someone else. A task can have several.
-- blocking = 0: work continues, this is just tracked · blocking = 1: the task is blocked (status 'waiting').
CREATE TABLE IF NOT EXISTS confirmations (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id           INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  what              TEXT NOT NULL DEFAULT '',     -- what exactly needs confirming
  waiting_on        TEXT NOT NULL DEFAULT '',     -- who / what
  trigger_condition TEXT NOT NULL DEFAULT '',     -- e.g. 'after UAT', 'after pilot'
  follow_up_date    TEXT,                         -- YYYY-MM-DD: chase it from this day
  blocking          INTEGER NOT NULL DEFAULT 0,
  status            TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','confirmed','cancelled')),
  answer            TEXT NOT NULL DEFAULT '',     -- what was confirmed
  created_at        TEXT NOT NULL,
  resolved_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_conf_task ON confirmations(task_id, status);

-- Milestones: ordered stages inside a task (Bot development -> SIP trunking -> ... -> Go live).
CREATE TABLE IF NOT EXISTS milestones (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  position    INTEGER NOT NULL,
  title       TEXT NOT NULL,
  target_date TEXT,              -- planned date (optional)
  done_at     TEXT,              -- when it was ticked done; NULL = not done yet
  created_at  TEXT NOT NULL,
  warn_days   INTEGER NOT NULL DEFAULT 2,  -- alert this many days before the target (and daily until done)
  remind_at   TEXT,              -- optional one-off reminder 'YYYY-MM-DD HH:MM'
  remind_note TEXT,
  reminded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ms_task ON milestones(task_id, position);

-- Files attached to a task — optionally to one of its updates or confirmations. Stored under
-- DATA_DIR/attachments/<task_id>/<stored_name>. Deleting the update/confirmation keeps the file on the task.
CREATE TABLE IF NOT EXISTS attachments (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id         INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  update_id       INTEGER REFERENCES task_updates(id) ON DELETE SET NULL,
  confirmation_id INTEGER REFERENCES confirmations(id) ON DELETE SET NULL,
  filename        TEXT NOT NULL,      -- original name, for display / download
  stored_name     TEXT NOT NULL,      -- name on disk (random prefix + safe name)
  size            INTEGER NOT NULL,
  mime            TEXT NOT NULL DEFAULT 'application/octet-stream',
  created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_att_task ON attachments(task_id);


-- Every notification attempt; ok=1 rows also de-duplicate (never send the same digest twice).
CREATE TABLE IF NOT EXISTS reminder_log (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id  INTEGER,                -- whose notification
  kind     TEXT NOT NULL,          -- morning|eod|due|task|test
  ref      TEXT NOT NULL,          -- e.g. '2026-12-18' or '12:2026-12-18'
  sent_at  TEXT NOT NULL,
  channels TEXT NOT NULL DEFAULT '',
  ok       INTEGER NOT NULL,
  error    TEXT
);
CREATE INDEX IF NOT EXISTS idx_rlog ON reminder_log(kind, ref, ok);

-- Pre-multi-user preferences; copied to the first admin's user_settings when they claim the data.
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS: dict[str, str] = {
    "notify_email": "0",
    "notify_teams": "0",
    "notify_macos": "1",
    "notify_browser": "0",
    "morning_time": "09:00",
    "eod_time": "18:00",
    "due_alert_time": "11:00",
    "workdays": "mon,tue,wed,thu,fri",
    # Quick captures before this time count as "planned"; after it, as "came up today".
    "plan_cutoff": "11:00",
    # How many recent progress updates to show under each task (the rest expand on click).
    "updates_shown": "3",
    # How many older updates each "Show more" click reveals.
    "updates_more": "5",
    # A waiting item with no movement for this many days is flagged "stale".
    "waiting_stale_days": "14",
    # Where this person's notifications go (email: blank = their sign-in email).
    "email_to": "",
    "teams_webhook": "",
}
# A new user starts with nothing switched on; macOS pop-ups only make sense on the machine running the app.
NEW_USER_SETTINGS = {"notify_email": "0", "notify_teams": "0", "notify_macos": "0"}

# Columns added after the first release: (table, column, DDL). Applied to existing databases on startup.
MIGRATIONS = [
    ("tasks", "user_id", "ALTER TABLE tasks ADD COLUMN user_id INTEGER REFERENCES users(id)"),
    ("tasks", "recurrence_id", "ALTER TABLE tasks ADD COLUMN recurrence_id INTEGER"),
    ("reminder_log", "user_id", "ALTER TABLE reminder_log ADD COLUMN user_id INTEGER"),
    ("tasks", "pinned", "ALTER TABLE tasks ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "remind_note", "ALTER TABLE tasks ADD COLUMN remind_note TEXT"),
    ("task_updates", "pinned", "ALTER TABLE task_updates ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"),
    ("milestones", "warn_days", "ALTER TABLE milestones ADD COLUMN warn_days INTEGER NOT NULL DEFAULT 2"),
    ("milestones", "remind_at", "ALTER TABLE milestones ADD COLUMN remind_at TEXT"),
    ("milestones", "remind_note", "ALTER TABLE milestones ADD COLUMN remind_note TEXT"),
    ("milestones", "reminded_at", "ALTER TABLE milestones ADD COLUMN reminded_at TEXT"),
]


class Conn(sqlite3.Connection):
    """A connection that knows whose diary it is working on (uid). See uid()."""
    uid: int | None = None


def uid(c: sqlite3.Connection) -> int:
    """The signed-in user for this connection. Fails closed: no user, no data."""
    u = getattr(c, "uid", None)
    if not u:
        raise PermissionError("No signed-in user for this request")
    return int(u)


def mine(c: sqlite3.Connection, alias: str = "") -> str:
    """SQL condition limiting `tasks` (or another table with user_id) to the signed-in user.
    The id is an int from the server side, never user input, so inlining it is safe."""
    return f"{alias + '.' if alias else ''}user_id = {uid(c)}"


def connect(uid: int | None = None) -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=10, check_same_thread=False, factory=Conn)
    conn.uid = uid
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def get_db(uid: int | None = None) -> Iterator[sqlite3.Connection]:
    """uid = the user whose data this connection may touch (None: users/sessions/admin work only)."""
    conn = connect(uid)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _tasks_needs_rebuild(status: str) -> bool:
    """True when the tasks table's CHECK constraint predates `status` ('waiting', later 'on_hold').

    SQLite can't ALTER a CHECK constraint, so those need the tasks table rebuilt (see _rebuild_tasks)."""
    with get_db() as c:
        r = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
    return bool(r) and f"'{status}'" not in r["sql"]


def _backup_before_migration() -> Path:
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = config.BACKUP_DIR / f"premigration-{datetime.now():%Y%m%d-%H%M%S}.db"  # not pruned by nightly job
    src, dst = connect(), sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest


def _rebuild_tasks() -> None:
    """Standard SQLite table rebuild: new table → copy rows → drop old → rename. All-or-nothing.

    Foreign keys are switched off for the swap, otherwise DROP TABLE would cascade-delete task_events and
    task_updates. Columns the old table lacks get their defaults."""
    _backup_before_migration()
    conn = connect()
    conn.isolation_level = None  # we manage the transaction ourselves
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DROP TABLE IF EXISTS tasks_new")
            conn.execute(TASKS_DDL.replace("CREATE TABLE IF NOT EXISTS tasks", "CREATE TABLE tasks_new"))
            old_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
            new_cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks_new)")]
            cols = ", ".join(c for c in new_cols if c in old_cols)
            conn.execute(f"INSERT INTO tasks_new ({cols}) SELECT {cols} FROM tasks")
            n_old = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            n_new = conn.execute("SELECT COUNT(*) FROM tasks_new").fetchone()[0]
            if n_old != n_new:
                raise RuntimeError(f"Migration copied {n_new} of {n_old} tasks")
            conn.execute("DROP TABLE tasks")
            conn.execute("ALTER TABLE tasks_new RENAME TO tasks")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("Migration broke task references")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.close()


_OLD_WAITING_COLUMNS = ("waiting_reason", "waiting_on", "trigger_condition", "follow_up_date",
                        "waiting_since", "confirmed_at", "confirmation_note")


def _migrate_waiting_columns() -> None:
    """v3 → v4: waiting details moved from columns on `tasks` to the `confirmations` table.

    Old 'waiting' tasks become an open, NON-blocking confirmation and go back to in progress: the old
    model wrongly took the whole task off the day when only one part was awaiting confirmation."""
    with get_db() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(tasks)")}
    if "waiting_reason" not in cols:
        return
    _backup_before_migration()
    with get_db() as c:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for t in c.execute("SELECT * FROM tasks WHERE status = 'waiting' OR confirmed_at IS NOT NULL").fetchall():
            if t["status"] == "waiting":
                c.execute("INSERT INTO confirmations(task_id, what, waiting_on, trigger_condition, follow_up_date, "
                          "blocking, status, created_at) VALUES (?,?,?,?,?,0,'open',?)",
                          (t["id"], t["waiting_reason"], t["waiting_on"], t["trigger_condition"], t["follow_up_date"],
                           t["waiting_since"] or t["updated_at"]))
                c.execute("UPDATE tasks SET status = 'in_progress', updated_at = ? WHERE id = ?", (now, t["id"]))
            else:
                c.execute("INSERT INTO confirmations(task_id, what, waiting_on, trigger_condition, blocking, status, "
                          "answer, created_at, resolved_at) VALUES (?,?,?,?,1,'confirmed',?,?,?)",
                          (t["id"], t["waiting_reason"], t["waiting_on"], t["trigger_condition"],
                           t["confirmation_note"], t["waiting_since"] or t["confirmed_at"], t["confirmed_at"]))
        for col in _OLD_WAITING_COLUMNS:
            if col in cols:
                c.execute(f"ALTER TABLE tasks DROP COLUMN {col}")


def _rebuild_day_entries() -> None:
    """Pre-multi-user day_entries were keyed by date alone; now (user_id, date). Rows keep user_id NULL until
    the first admin claims them. Same all-or-nothing rebuild as _rebuild_tasks."""
    with get_db() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(day_entries)")}
    if not cols or "user_id" in cols:
        return
    _backup_before_migration()
    conn = connect()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DROP TABLE IF EXISTS day_entries_new")
            conn.execute(DAY_ENTRIES_DDL.replace("CREATE TABLE IF NOT EXISTS day_entries", "CREATE TABLE day_entries_new"))
            conn.execute("INSERT INTO day_entries_new(user_id, date, notes, updated_at) "
                         "SELECT NULL, date, notes, updated_at FROM day_entries")
            n_old = conn.execute("SELECT COUNT(*) FROM day_entries").fetchone()[0]
            n_new = conn.execute("SELECT COUNT(*) FROM day_entries_new").fetchone()[0]
            if n_old != n_new:
                raise RuntimeError(f"Migration copied {n_new} of {n_old} diary notes")
            conn.execute("DROP TABLE day_entries")
            conn.execute("ALTER TABLE day_entries_new RENAME TO day_entries")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def init_db() -> None:
    with get_db() as c:
        c.executescript(USERS_DDL)          # referenced by the tables rebuilt / altered below
    if _tasks_needs_rebuild("waiting"):
        _rebuild_tasks()
    _rebuild_day_entries()
    with get_db() as c:
        # add any later columns (to tables that already exist) before the schema's indexes reference them
        for table, column, ddl in MIGRATIONS:
            existing = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            if existing and column not in existing:
                c.execute(ddl)
        c.executescript(SCHEMA)
        c.executemany(
            "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", DEFAULT_SETTINGS.items()
        )
    _migrate_waiting_columns()
    if _tasks_needs_rebuild("on_hold"):     # after the v3 → v4 move: a rebuild drops the old waiting columns
        _rebuild_tasks()
        with get_db() as c:
            c.executescript(SCHEMA)          # the rebuild dropped the tasks indexes; recreate them


def get_settings(c: sqlite3.Connection) -> dict[str, str]:
    """The signed-in user's settings over the defaults."""
    s = dict(DEFAULT_SETTINGS)
    s.update({r["key"]: r["value"] for r in c.execute("SELECT key, value FROM user_settings WHERE user_id = ?",
                                                      (uid(c),))})
    me = c.execute("SELECT email, role FROM users WHERE id = ?", (uid(c),)).fetchone()
    s["_account_email"], s["_role"] = (me["email"], me["role"]) if me else ("", "user")
    s["_uid"] = str(uid(c))
    return s


def set_settings(c: sqlite3.Connection, values: dict[str, str]) -> None:
    values = {k: v for k, v in values.items() if not k.startswith("_")}
    unknown = set(values) - set(DEFAULT_SETTINGS)
    if unknown:
        raise ValueError(f"Unknown setting(s): {', '.join(sorted(unknown))}")
    u = uid(c)
    c.executemany(
        "INSERT INTO user_settings(user_id, key, value) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
        [(u, k, v) for k, v in values.items()],
    )
