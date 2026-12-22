# Work Diary: developer guide

This guide is for someone who knows PHP and is new to Python. It explains how the project is built, where
everything lives, how to run and test it, and how to add a feature safely. Read sections 1 to 4 once; after
that, use the rest as a reference.

---

## 1. The big picture

Work Diary is a small web app plus a command-line tool, both working on one SQLite database file.

```
Browser ──HTTP──▶ FastAPI app (workdiary/web.py) ──▶ business logic (tasks.py, milestones.py, …) ──▶ SQLite file
                         │                                                                        data/workdiary.db
                         └─ renders HTML with Jinja templates (workdiary/templates/*.html)

Terminal ── wd … ──▶ CLI (workdiary/cli.py) ──▶ same business logic ──▶ same database

Background (inside the web app) ── every minute ──▶ scheduler.py ──▶ digest.py builds a message ──▶ notify.py sends it
                                                                                    (email / Teams / macOS)
```

- **Server-rendered.** Pages are plain HTML forms. No React, no build step. A button is a `<form method="post">`.
  The server does the work and redirects back with a short message (`?msg=…`) that shows as a toast.
- **One process.** `wd serve` starts the web server, and the reminder scheduler runs inside it.
- **One database file.** `data/workdiary.db` (SQLite). Uploaded documents are in `data/attachments/<task id>/`.
- **Multi-user.** Every task belongs to a user (`tasks.user_id`). Every query is limited to the signed-in user
  (section 7). Get that rule wrong and people see each other's diaries, so read section 7 before writing SQL.

---

## 2. Python for a PHP developer

| PHP world | This project (Python) |
|---|---|
| `composer.json` | `pyproject.toml` (dependencies, the `wd` command) |
| `vendor/` | `.venv/` (the *virtual environment*: Python + installed packages for this project only) |
| `composer install` | `.venv/bin/pip install -e ".[dev]"` |
| Laravel / Slim routes + controllers | FastAPI functions with `@app.get(...)` / `@app.post(...)` in `web.py` |
| Blade / Twig | Jinja2 templates in `workdiary/templates/` (Twig is a copy of Jinja, so the syntax is almost identical) |
| PDO | Python's built-in `sqlite3` module (no ORM: we write SQL by hand) |
| PHPUnit | pytest (`tests/`) |
| Artisan / Symfony Console | Typer (`cli.py`, the `wd` command) |
| `.env` + `getenv()` | `.env` loaded by python-dotenv, read in `config.py` with `os.getenv()` |
| Cron | APScheduler, inside the web process (`scheduler.py`) |

Language differences that trip people up:

- **Indentation is the syntax.** There are no `{ }`. A block is everything indented under a line ending in `:`.
  Use 4 spaces. Never mix tabs and spaces. An `IndentationError` almost always means this.
- **No `$` and no `;`.** `name = "Asha"`, not `$name = "Asha";`.
- **Arrays:** a PHP list `[1, 2]` is a Python **list** `[1, 2]`. A PHP associative array `['a' => 1]` is a
  Python **dict** `{"a": 1}`. Read with `d["a"]` (error if missing) or `d.get("a")` (None if missing).
- **`null` is `None`; `true`/`false` are `True`/`False`; `&&`, `||`, `!` are `and`, `or`, `not`.**
- **String building:** `f"Task #{task_id} moved"` is like PHP's `"Task #{$taskId} moved"`.
- **`with … as c:`** opens something and closes it for you, even if there's an error, like a try/finally.
  `with get_db() as c:` opens a database connection, **commits** if the block finishes normally,
  **rolls back** if an exception happens, then closes.
- **Exceptions:** `raise ValueError("message")` is `throw new Exception("message")`.
  `try: … except ValueError as e:` is `try { … } catch (Exception $e) { … }`.
- **Type hints** like `def get_task(c, task_id: int) -> dict | None:` are documentation. Python does not enforce
  them; FastAPI uses them to read and convert form fields.
- **Decorators** (`@app.post("/x")` above a function) register the function. Think of it as `Route::post('/x', …)`.
- **`lambda c: tasks.set_pinned(c, 5, True)`** is a tiny anonymous function, like `fn($c) => …` in PHP.
- **Imports:** `from . import tasks` means "the `tasks.py` file in this same package". Then call
  `tasks.get_task(...)`.

---

## 3. Getting it running

### First time on a machine
```bash
cd ~/Projects/workdiary
./scripts/setup.sh          # creates .venv, installs packages, creates .env and the database
```

### Every day
```bash
cd ~/Projects/workdiary
source .venv/bin/activate   # optional: lets you type `wd`, `pytest`, `python` without the .venv/bin/ prefix
```

| Task | Command |
|---|---|
| Run the tests | `.venv/bin/pytest -q` |
| Run one test file / one test | `.venv/bin/pytest -q tests/test_web.py` · `.venv/bin/pytest -q -k duplicate` |
| Run a dev server **on a copy of the data** (recommended while coding) | see "Safe dev server" below |
| Restart the always-on app (after Python changes) | `launchctl kickstart -k gui/$(id -u)/local.workdiary` |
| Watch the app's log | `tail -f ~/Library/Logs/workdiary.log` |
| Look inside the database | `sqlite3 data/workdiary.db` then e.g. `.tables`, `SELECT id, title FROM tasks;`, `.quit` |

**What needs a restart?** Templates (`.html`) and CSS reload by themselves: refresh the browser. Python files
(`.py`) need a restart of the server.

### Safe dev server (does not touch your real diary)
The always-on app (launchd) uses port 8765 and your real data. While developing, run a second copy on port 8799
with a **copy** of the data:

```bash
mkdir -p /tmp/wd-dev && sqlite3 data/workdiary.db ".backup /tmp/wd-dev/workdiary.db"
WORKDIARY_DATA=/tmp/wd-dev WORKDIARY_NO_SCHEDULER=1 \
  .venv/bin/uvicorn workdiary.web:app --port 8799 --reload
```
Open http://localhost:8799. `--reload` restarts automatically when you save a `.py` file.
`WORKDIARY_NO_SCHEDULER=1` stops the copy from sending real reminders. Stop it with Ctrl-C.

---

## 4. Where everything lives

```
workdiary/                  the application (a Python "package")
  config.py                 paths and settings from .env (data folder, port, URL, secure cookies)
  db.py                     schema (CREATE TABLE …), migrations, connections, per-user settings, mine()/uid()
  auth.py                   users, passwords (scrypt), sessions, registration/approval, sign-in throttle
  tasks.py                  the core: tasks, status, carry-forward, updates, confirmations, merge, day view,
                            search, history, stats. Most features start here.
  milestones.py             milestones on a task: add/insert, reorder, done dates, warnings, reminders
  attachments.py            uploaded documents: save to disk, list, delete, "documents in one place"
  recurring.py              repeating tasks: rules (every Mon/Thu, monthly…), making each day's copy
  tasktemplates.py          task templates: save a task + its milestone names, start new tasks from it
  report.py                 the "Status update" text on the Review page
  board.py                  the Week board: which task goes in which day column
  timetrack.py              time tracking: timer start/stop, time added by hand, totals, Review summary
  push.py                   browser (Web Push) notifications: keys, subscribed devices, sending
  digest.py                 builds notification messages (morning digest, end of day, reminders) as data
  notify.py                 sends a message: browser push, email (SMTP or webhook), Teams (webhook), macOS pop-up
  scheduler.py              background jobs: per-user digests, due alerts, reminders, nightly backup
  export.py                 JSON / CSV / Markdown export, database backup
  web.py                    every web page and button (routes), the sign-in gate, Jinja filters
  cli.py                    the `wd` command
  templates/                Jinja HTML. base.html = page frame; _macros.html = reusable pieces (task row, menus…)
  static/style.css          all styling
  static/sw.js, manifest.webmanifest, icons/   browser notifications + "install as an app"
tests/
  conftest.py               test setup: fresh database per test, one admin user (id 1), signed_in() helper
  test_core.py              logic tests (tasks, milestones, reminders, migrations…)
  test_web.py               page/button tests through a fake browser (TestClient)
  test_accounts.py          multi-user: privacy, approval, sign-in, admin rules
scripts/setup.sh            first-time install
scripts/install-launchd.sh  always-on at login (macOS)
data/                       YOUR DATA. Never commit. (database, attachments, backups)
.env                        secrets. Never commit.
```

**Rule of thumb for "where do I put my code?"**
- Rules, calculations, SQL → `tasks.py` (or `milestones.py` / `attachments.py` if it's about those).
- A new button or page → a route in `web.py` that calls the function above, plus HTML in `templates/`.
- Looks → `static/style.css` (append at the end; later rules win).
- Same feature in the terminal → a command in `cli.py` calling the same function.

Keep logic out of `web.py` and templates. Then the CLI, the scheduler and the tests can all use it.

---

## 5. How one click works, end to end

Example: clicking **📌 Pin** on a task on the Today page.

1. **Template** (`_macros.html`, the task row) renders a small form:
   ```html
   <form method="post" action="/task/5/pin">
     <input type="hidden" name="next" value="/">      <!-- where to come back to -->
     <button name="pinned" value="1">📌 Pin</button>
   </form>
   ```
2. **Sign-in gate** (`AuthGate` in `web.py`) runs first on every request. It reads the session cookie, finds the
   user, and remembers them for this request. Not signed in → redirect to `/login`. Form posted from another
   website → 403.
3. **Route** in `web.py`:
   ```python
   @app.post("/task/{task_id}/pin")
   def task_pin(task_id: int, pinned: Annotated[str, Form()] = "1", next: Annotated[str, Form()] = "/"):
       on = pinned == "1"
       return _act(lambda c: tasks.set_pinned(c, task_id, on), next, f"#{task_id} {'pinned 📌' if on else 'unpinned'}")
   ```
   FastAPI reads `task_id` from the URL and `pinned` / `next` from the form, converting types from the hints.
4. **`_act`** (helper in `web.py`) opens a database connection **for the signed-in user**, runs the function,
   and turns errors into responses:
   - `LookupError` (not found, or not yours) → 404 page.
   - `ValueError` (bad input) → redirect back with `?msg=⚠️ …` (a yellow toast).
   - Success → redirect back with `?msg=#5 pinned 📌`.
5. **Logic** in `tasks.py`: `set_pinned()` calls `update_task()`. That validates the fields, writes the change,
   and records an event in `task_events` (used by History).
6. **Redirect → GET /** → the Today page renders again, and `base.html` shows `msg` as the toast.

This is the classic Post/Redirect/Get pattern, the same as in a plain PHP app.

---

## 6. The database

### Main tables (all defined in `db.py`)
| Table | What it holds |
|---|---|
| `users`, `sessions` | accounts (pending/active/rejected/disabled, admin/user) and signed-in browsers |
| `user_settings` | each person's settings (times, channels, Email to, Teams link) |
| `tasks` | one row per task; `user_id` = owner; `plan_date` = the day it sits on |
| `task_updates` | progress notes under a task (newest shown first; can be pinned) |
| `task_events` | history: created, rolled, rescheduled, done, dropped, merged… |
| `confirmations` | "waiting for someone to confirm"; `blocking=1` blocks the task |
| `milestones` | steps of a task, with `position`, `target_date`, `done_at`, reminder |
| `attachments` | uploaded files (the file itself is on disk) |
| `day_entries` | free-text notes per user per day |
| `reminder_log` | every notification attempt; also stops duplicates |

Child tables (`task_updates`, `confirmations`, `milestones`, `attachments`, `task_events`) point to `tasks.id`
with `ON DELETE CASCADE`: deleting a task deletes its children.

### Reading and writing
```python
from .tasks import rows
from .db import mine

with get_db() as c:                                     # (inside web.py: the signed-in user's connection)
    one  = c.execute("SELECT * FROM tasks WHERE id = ?", (5,)).fetchone()        # a Row or None
    many = rows(c, f"SELECT * FROM tasks WHERE {mine(c)} AND status = ?", ("done",))   # list of dicts
    c.execute("UPDATE tasks SET title = ? WHERE id = ?", ("New title", 5))
# leaving the `with` block commits
```
- **Always use `?` placeholders for values** (like PDO prepared statements). Never put user input into the SQL
  string with an f-string. (`mine(c)` is the one exception, because it inserts a number the server controls.)
- Dates are stored as text: `'2026-12-22'` and `'2026-12-22 17:30:00'`. They sort correctly as strings.

### Adding a column (a "migration")
There is no migration framework; it is two edits in `db.py`:
1. Add the column to the `CREATE TABLE` statement (for brand-new databases).
2. Add a line to `MIGRATIONS` (for existing databases; it runs at startup if the column is missing):
   ```python
   ("tasks", "estimate_hours", "ALTER TABLE tasks ADD COLUMN estimate_hours REAL"),
   ```
3. If people should be able to edit it, add it to `EDITABLE` in `tasks.py` (and validate it in `update_task`).

SQLite can't change or drop columns easily. Changing an existing column needs a table rebuild: see
`_rebuild_tasks()` and `_rebuild_day_entries()` in `db.py` for the safe, all-or-nothing way. Always back up first.

---

## 7. Multi-user rules (read before writing any SQL)

Every connection knows whose diary it may touch:

- `db.get_db(uid)` opens a connection for user `uid`. In `web.py`, `get_db()` (no argument) does this for the
  signed-in user automatically. In `cli.py`, `get_db()` uses the first admin, or `WD_USER=email`.
- `db.mine(c)` returns the SQL condition `user_id = <that user>`. `db.uid(c)` returns the id.
- If a connection has **no user**, `mine()` and `uid()` raise `PermissionError`. That's deliberate: a bug
  shows up as an error, never as someone else's data.

The rules:

1. **Every query on `tasks` adds `{mine(c)}`:**
   `rows(c, f"SELECT * FROM tasks WHERE {mine(c)} AND plan_date = ?", (d,))`
2. **Child tables** (updates, milestones, confirmations, attachments, events) don't have `user_id`. Scope them
   through the task: `… WHERE task_id IN (SELECT id FROM tasks WHERE {mine(c)})`, or join `tasks t` and add
   `{mine(c, 't')}`.
3. **Anything looked up by an id from the URL** (task, update, milestone, confirmation, file) must go through a
   scoped lookup: `tasks._require(c, task_id)`, `tasks.get_confirmation`, `milestones._get`,
   `attachments.get`. Another person's id then raises `LookupError`, which becomes a 404.
4. **New rows on `tasks`** set `user_id` (see `add_task`: it uses `uid(c)`). New child rows inherit ownership
   from their task.
5. **Admin-only pages** call `require_admin()` at the top of the route.
6. **Account work** (users, sessions) uses `db.get_db()` with no user. That connection can't read diaries, which
   is what we want.

`tests/test_accounts.py::test_diaries_are_private` signs in as a second user and checks that nothing of the first
user's leaks through any page. **When you add a page or button that shows or changes diary data, add its URL
to that test.**

---

## 8. Templates and CSS

- **`base.html`** is the frame (header, nav, toast, small JavaScript helpers). Pages start with
  `{% extends "base.html" %}` and fill `{% block content %}`.
- **`_macros.html`** holds reusable pieces, like functions: `task_row`, `task_menu` (the "More" menu),
  `remind_pop`, `status_pop`, `ms_strip` (milestones), `updates_block`… Use them in a page with
  `{% from "_macros.html" import task_row %}` and `{{ task_row(t, here) }}`.
- **Variables:** `{{ t.title }}` prints, HTML-escaped automatically (safe from XSS). `{% if %}`, `{% for %}` work like Twig.
- **Filters** turn values into display text: `{{ t.due_date | short }}` → "Fri 25 Dec". The custom ones
  (`short`, `when`, `when_short`, `stamp`, `filesize`, `filekind`) are defined at the top of `web.py`.
- **`here`** is the current page URL. Forms send it back as `next` so you return to the same place after a click.
- **CSS:** one file, `static/style.css`. Colours are variables at the top (`--accent` teal, `--bad` red,
  `--wait` purple…), with a dark-mode block below. Add new rules at the **end** of the file.
- **Popovers/menus** are `<details class="pop-wrap"><summary>…</summary><div class="pop">…</div></details>`.
  They need no JavaScript to open. The script in `base.html` closes them when you click outside, and keeps them on screen.

---

## 9. Background jobs and notifications

- `scheduler.py` runs inside the web server (not in tests, and not when `WORKDIARY_NO_SCHEDULER=1`).
- **Every minute:**
  - `run_schedules()` checks each active user's own morning / due-alert / end-of-day time and sends what's due.
    It still sends if the app was down at that time, as long as it's back within 3 hours.
  - `run_task_reminders()` sends task and milestone "remind me at" reminders.
- **Nightly at 23:30:** a backup of the database.
- **Duplicates:** before sending, jobs check `reminder_log` (`already_sent`), so a restart never sends the same
  digest twice.
- **How a message is built and sent:**
  - `digest.py` builds a `Message` (title, summary, sections of lines) as plain data.
  - `notify.send(msg, settings)` sends it on each channel the user switched on, and returns `{channel: error or None}`.
  - One broken channel never stops the others.
- **Where messages go:**
  - Email goes to the user's "Email to" setting, or else their sign-in email, through the SMTP server in `.env`.
  - Teams goes to the user's own webhook link.
  - macOS pop-ups are for admins only.
- In tests, `notify.send` is always replaced (monkeypatched) with a fake, so tests never send anything.

---

## 10. Worked example: add a "Duplicate" item to the task's More menu

This was tested on a copy of the project: the code below works as written, and the full suite passes with it.

**Step 1: logic** (end of `workdiary/tasks.py`)
```python
def duplicate_task(c: sqlite3.Connection, task_id: int) -> int:
    """Copy a task (title, description, priority, tags, due date) onto today as a new to-do. Returns the new id."""
    t = _require(c, task_id)                       # raises LookupError if it isn't yours -> 404
    new_id = add_task(c, t["title"] + " (copy)", description=t["description"], priority=t["priority"],
                      tags=t["tags"], due_date=t["due_date"])
    _note(c, new_id, f"Copied from #{task_id}")    # shows in the new task's updates
    return new_id
```
`_require` keeps it private (rule 3 in section 7); `add_task` sets the owner (rule 4).

**Step 2: route** (`workdiary/web.py`, next to the other `/task/{task_id}/…` routes)
```python
@app.post("/task/{task_id}/duplicate")
def task_duplicate(task_id: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: tasks.duplicate_task(c, task_id), next, f"#{task_id} copied to today")
```

**Step 3: button** (`workdiary/templates/_macros.html`, inside `task_menu`, just above `<div class="mi-sep"></div>`)
```html
<form method="post" action="/task/{{ t.id }}/duplicate">{{ hidden_next(here) }}
  <button class="mi">⧉&nbsp; Duplicate</button>
</form>
```

**Step 4: test** (end of `tests/test_web.py`)
```python
def test_duplicate_task_web():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Weekly report !high #ops"})
        r = client.post("/task/1/duplicate", data={"next": "/"}, follow_redirects=False)
        assert r.status_code == 303 and "copied" in r.headers["location"]
        assert "Weekly report (copy)" in client.get("/").text
    with db.get_db(1) as c:
        copy = tasks.get_task(c, 2)
        assert copy["priority"] == "high" and copy["tags"] == "ops"
```
Also add `"/task/1/duplicate"` to the list of POST URLs in `test_diaries_are_private` (tests/test_accounts.py),
so a second user is proven to get a 404.

**Step 5: run and try**
```bash
.venv/bin/pytest -q                       # all green?
# then try it on the safe dev server (section 3), or restart the real app:
launchctl kickstart -k gui/$(id -u)/local.workdiary
```

**Optional step 6: CLI** (`workdiary/cli.py`): `wd dup 5`
```python
@app.command("dup")
def dup(task_id: int):
    """Copy a task onto today."""
    try:
        with get_db() as c:
            new_id = tasks.duplicate_task(c, task_id)
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"Copied #{task_id} → #{new_id}")
```

Almost every feature in this project follows these same steps: logic, route, template, test, then optionally CLI.

---

## 11. Tests

- `.venv/bin/pytest -q` runs everything (about 7 seconds). Run it before every commit.
- Each test gets a **fresh empty database** in a temp folder and one admin user (id 1); see `tests/conftest.py`.
  Your real data is never touched.
- **Logic test** (`test_core.py`): use the `conn` fixture, a connection for user 1:
  ```python
  def test_something(conn):
      tid = tasks.add_task(conn, "Write report")
      tasks.set_status(conn, tid, "done")
      assert tasks.get_task(conn, tid)["completed_at"] is not None
  ```
- **Page test** (`test_web.py`): `with signed_in(TestClient(app)) as client:` then `client.get(...)` /
  `client.post(...)`. Use `follow_redirects=False` to inspect the redirect and its `?msg=`.
- **Notifications:** replace the sender, then check what would have been sent:
  `monkeypatch.setattr(notify, "send", lambda msg, settings=None, channels=None: sent.append(msg) or {"email": None})`.
- A failing test prints the line and the values. Read the `E   …` lines first.

---

## 12. When something goes wrong

| You see | Usually means | Do |
|---|---|---|
| `IndentationError` / `SyntaxError` | a missing `:` or wrong indentation | look at the line number, and the line above it |
| `NameError: name 'x' is not defined` | typo, or a missing import at the top of the file | add `from . import x` / fix the name |
| `KeyError: 'title'` | a dict doesn't have that key | `print(t.keys())`; use `t.get("title")` if it can be missing |
| Page says **422** | a form field the route requires wasn't sent (name mismatch between HTML and Python) | compare the `name="…"` in the form with the route's parameters |
| **404** on your own task | the lookup isn't finding it, or you're signed in as someone else | check the id and the signed-in user |
| `PermissionError: No signed-in user` | a query ran on a connection without a user | use `get_db()` in web.py, `get_db(uid)` elsewhere |
| `sqlite3.OperationalError: no such column` | a new column without a migration | add it to `MIGRATIONS` (section 6) and restart |
| `ambiguous column name` | two joined tables both have that column | prefix it: `t.created_at`, `cf.created_at` |
| Python change has no effect | the server wasn't restarted | `launchctl kickstart -k gui/$(id -u)/local.workdiary` |
| "Port 8765 is already in use" | the always-on app is already running | use the dev server on 8799, or restart with launchctl |
| App won't start | see the error | `tail -50 ~/Library/Logs/workdiary.log` |

**Debugging tip:** add `print("DEBUG", value)` in a route. It appears in the terminal running the dev server, or
in `~/Library/Logs/workdiary.log` for the always-on app. Remove it afterwards. For a real debugger, put
`breakpoint()` on a line and run a single test with `.venv/bin/pytest -q -k name -s`. It stops there
(`p variable` prints, `n` next line, `c` continue).

---

## 13. Saving your work (git)

This repository commits as **vishal &lt;vveema13@gmail.com&gt;**. That identity is set inside this repo only, so
your work account is never used here. Check with `git config user.email`.

```bash
.venv/bin/pytest -q                                   # 1. tests green
git status                                            # 2. see what changed (data/ and .env never appear)
git add -A
git commit -m "Duplicate a task from the More menu"   # 3. describe what changed for the user
git push                                              # 4. to github.com/vveema13/WorkDiary-Managemnt-Python-FastAPI
launchctl kickstart -k gui/$(id -u)/local.workdiary   # 5. run the new code
```
Never commit `data/` (everyone's diaries) or `.env` (passwords). Both are in `.gitignore`.

---

## 14. Habits that keep this project healthy

- **Put logic in `tasks.py` (or a sibling module), not in routes or templates.**
- **Every query on diary data is scoped** (section 7). Add new URLs to the privacy test.
- **Validate input in the logic function and `raise ValueError("message the user can read")`.** The route turns
  it into a yellow toast.
- **Change data only inside `with get_db() as c:`.** It commits or rolls back as one unit.
- **Back up before touching the real database by hand:** `sqlite3 data/workdiary.db ".backup data/backups/manual.db"`.
- **Work on a copy** (safe dev server) while experimenting.
- **Small steps:** change one thing, run the tests, look at it in the browser, commit.

---

## 15. Learning more

- **Python basics, fast:** the official tutorial, sections 3 to 9 (https://docs.python.org/3/tutorial/).
- **FastAPI tutorial** (forms, path parameters): https://fastapi.tiangolo.com/tutorial/
- **Jinja templates:** https://jinja.palletsprojects.com/en/stable/templates/ (if you know Twig, skim it)
- **SQLite SQL:** https://www.sqlite.org/lang.html
- **pytest basics:** https://docs.pytest.org/en/stable/getting-started.html
- **In this repo:** `README.md` (features, setup, notifications, server deployment) and
  `docs/waiting-and-ui-redesign.md` (why "waiting for confirmation" works the way it does).

A good first exercise: do the worked example in section 10 yourself. Then try a small change of your own, for
example showing a task's creation date in the More menu.
