"""FastAPI web UI (server-rendered HTML forms, no JS build) + embedded reminder scheduler."""
from __future__ import annotations

import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, config, milestones, attachments, db, digest, export, notify, scheduler as jobs, tasks, timetrack
from .db import get_settings, set_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _short(s) -> str:
    return date.fromisoformat(str(s)[:10]).strftime("%a %d %b") if s else ""


def _age(plan_date: str) -> str:
    n = (date.today() - date.fromisoformat(plan_date)).days
    return "from yesterday" if n == 1 else f"{n} days old"


def _when(ts) -> str:
    if not ts:
        return ""
    d = date.fromisoformat(str(ts)[:10])
    return f"today {ts[11:16]}" if d == date.today() else f"{d:%a %d %b} {ts[11:16]}"


def _stamp(ts) -> str:
    """Short date for the update time column: today shows the time; older entries show the day."""
    if not ts:
        return ""
    d = date.fromisoformat(str(ts)[:10])
    delta = (date.today() - d).days
    if delta == 0:
        return ts[11:16]
    if delta == 1:
        return "Yesterday"
    if 1 < delta < 7:
        return f"{d:%a}"
    return f"{d:%d %b}".lstrip("0")


def _when_short(ts) -> str:
    """Compact label for the ⏰ button: '16:30', 'tmrw 10:00', 'Mon 09:00', '24 Dec'."""
    if not ts:
        return ""
    d = date.fromisoformat(str(ts)[:10])
    delta = (d - date.today()).days
    if delta == 0:
        return ts[11:16]
    if delta == 1:
        return f"tmrw {ts[11:16]}"
    if 1 < delta < 7:
        return f"{d:%a} {ts[11:16]}"
    return f"{d:%d %b}"


templates.env.filters["short"] = _short
templates.env.filters["filekind"] = lambda n: attachments.kind_of(n or "")
templates.env.filters["when"] = _when
templates.env.filters["when_short"] = _when_short
templates.env.filters["stamp"] = _stamp
templates.env.filters["filesize"] = attachments.human_size
templates.env.filters["dur"] = timetrack.fmt
templates.env.globals.update(age=_age, today_iso=lambda: date.today().isoformat(), timedelta=timedelta)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    app.state.scheduler = None
    if os.getenv("WORKDIARY_NO_SCHEDULER") != "1":
        sched = jobs.build_scheduler()
        sched.add_job(jobs.catch_up, id="catch_up")  # no trigger = run once, right away
        sched.start()
        app.state.scheduler = sched
    yield
    if app.state.scheduler:
        app.state.scheduler.shutdown(wait=False)


app = FastAPI(title="Work Diary", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


# --------------------------------------------------------------------------- sign-in gate
#
# Every request passes AuthGate. It finds the signed-in user from the session cookie and puts them in a
# context variable; get_db() below opens a connection scoped to that user, so every query in tasks.py etc.
# only sees their own diary. No user → no data (db.uid() raises).

COOKIE = "wd_session"
_current: ContextVar[dict | None] = ContextVar("wd_user", default=None)
PUBLIC = ("/login", "/register", "/forgot", "/reset/", "/static/", "/sw.js", "/manifest.webmanifest")


def get_db():
    """A connection for the signed-in user's own data."""
    u = _current.get()
    return db.get_db(u["id"] if u else None)


def current_user() -> dict:
    u = _current.get()
    if not u:
        raise HTTPException(401, "Sign in first")
    return u


def require_admin() -> dict:
    u = current_user()
    if u["role"] != "admin":
        raise HTTPException(403, "Only an admin can do that")
    return u


def _is_local(client_host: str | None) -> bool:
    return client_host in ("127.0.0.1", "::1", "localhost")


def _same_origin(request: Request) -> bool:
    """Blocks form posts from other websites (CSRF). Browsers send Origin / Sec-Fetch-Site on POSTs."""
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = request.headers.get("origin")
    if not origin or origin == "null":
        return origin != "null"
    return urlsplit(origin).netloc == request.headers.get("host", "")


def _lookup(token: str | None) -> tuple[bool, dict | None]:
    with db.get_db() as c:
        if not auth.count_users(c):
            return False, None
        return True, auth.session_user(c, token)


SECURITY_HEADERS = [(b"x-frame-options", b"DENY"), (b"referrer-policy", b"same-origin"),
                    (b"x-content-type-options", b"nosniff")]


class AuthGate:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        request = Request(scope)
        path = scope["path"]

        async def send_secure(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                have = {k.lower() for k, _ in headers}
                message["headers"] = headers + [(k, v) for k, v in SECURITY_HEADERS if k not in have]
            await send(message)

        if path.startswith("/static/") or path in ("/sw.js", "/manifest.webmanifest"):
            return await self.inner(scope, receive, send)
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
            return await PlainTextResponse("Blocked: this form was sent from another website.", 403)(
                scope, receive, send_secure)
        have_users, user = await run_in_threadpool(_lookup, request.cookies.get(COOKIE))
        target = None
        if not have_users:
            target = None if path == "/setup" else "/setup"
        elif path == "/setup":
            target = "/login"
        elif user is None and not path.startswith(PUBLIC):
            nxt = path + ("?" + scope["query_string"].decode() if scope.get("query_string") else "")
            target = "/login" + ("?" + urlencode({"next": nxt}) if request.method == "GET" and path != "/" else "")
        elif user is not None and path in ("/login", "/register") and request.method == "GET":
            target = "/"
        if target:
            return await RedirectResponse(target, status_code=303)(scope, receive, send_secure)
        scope.setdefault("state", {})["user"] = user
        token = _current.set(user)
        try:
            await self.inner(scope, receive, send_secure)
        finally:
            _current.reset(token)


app.add_middleware(AuthGate)


# --------------------------------------------------------------------------- helpers

def _iso(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def _redirect(next_url: str = "/", msg: str | None = None) -> RedirectResponse:
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/"
    parts = urlsplit(next_url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "msg"]
    if msg:
        q.append(("msg", msg))
    return RedirectResponse(parts.path + ("?" + urlencode(q) if q else ""), status_code=303)


def _here(request: Request) -> str:
    q = [(k, v) for k, v in request.query_params.multi_items() if k != "msg"]
    return request.url.path + ("?" + urlencode(q) if q else "")


_LIVE = "t.status IN ('pending','in_progress','waiting','on_hold')"


def _render(request: Request, template: str, **ctx):
    me = _current.get()
    if not me:
        return templates.TemplateResponse(request, template, {"msg": request.query_params.get("msg"), "me": None, **ctx})
    with get_db() as c:  # header badge + autocomplete for the "waiting on" field, on every page
        t = tasks.today().isoformat()
        nav = {
            "nav_waiting": c.execute(f"SELECT COUNT(*) FROM confirmations cf JOIN tasks t ON t.id = cf.task_id "
                                     f"WHERE cf.status = 'open' AND {db.mine(c, 't')} AND {_LIVE}").fetchone()[0],
            "nav_followups": c.execute(f"SELECT COUNT(*) FROM confirmations cf JOIN tasks t ON t.id = cf.task_id "
                                       f"WHERE cf.status = 'open' AND {db.mine(c, 't')} AND {_LIVE} "
                                       f"AND cf.follow_up_date <= ?",
                                       (t,)).fetchone()[0],
            "wait_on_opts": tasks.waiting_on_options(c),
            "me": me,
            "nav_pending_users": auth.pending_count(c) if me["role"] == "admin" else 0,
            "nav_timer": timetrack.running(c),
        }
    return templates.TemplateResponse(
        request, template, {"msg": request.query_params.get("msg"), "here": _here(request), **nav, **ctx})


# --------------------------------------------------------------------------- day / capture

@app.get("/")
def day_page(request: Request, d: str | None = None):
    day = _iso(d) or tasks.today()
    with get_db() as c:
        v = tasks.day_view(c, day)
        src = tasks.default_source(c)
        from . import tasktemplates
        tpls = tasktemplates.list_all(c)
    return _render(request, "day.html", v=v, default_source=src, tpls=tpls,
                   prev=(day - timedelta(days=1)).isoformat(), next=(day + timedelta(days=1)).isoformat())


Files = Annotated[list[UploadFile] | None, File()]


@app.post("/capture")
def capture(text: Annotated[str, Form()], source: Annotated[str, Form()] = "auto",
            day: Annotated[str, Form()] = "", files: Files = None, next: Annotated[str, Form()] = "/"):
    ups = _uploads(files)
    try:
        with get_db() as c:
            tid = tasks.capture(c, text, source=None if source == "auto" else source, base=_iso(day))
            if ups:
                attachments.save_many(c, tid, ups)     # same transaction: a bad file means no half-made task
            t = tasks.get_task(c, tid)
    except ValueError as e:
        return _redirect(next, f"⚠️ {e}")
    where = "" if t["plan_date"] == (day or tasks.today().isoformat()) else f" (on {_short(t['plan_date'])})"
    return _redirect(next, f"Added #{tid}{where}" + (f" · 📎 {len(ups)} file(s)" if ups else ""))


@app.post("/notes")
def save_notes(day: Annotated[str, Form()], notes: Annotated[str, Form()] = "",
               next: Annotated[str, Form()] = "/"):
    with get_db() as c:
        tasks.save_notes(c, day, notes)
    return _redirect(next, "Notes saved")


# --------------------------------------------------------------------------- task actions

def _act(fn, next_url: str, ok_msg: str):
    try:
        with get_db() as c:
            fn(c)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        return _redirect(next_url, f"⚠️ {e}")
    return _redirect(next_url, ok_msg)


@app.post("/task/{task_id}/status")
def task_status(task_id: int, status: Annotated[str, Form()], next: Annotated[str, Form()] = "/"):
    labels = {"done": "Done ✓", "in_progress": "In progress", "pending": "To do", "dropped": "Dropped",
              "on_hold": "On hold ⏸"}
    return _act(lambda c: tasks.set_status(c, task_id, status), next, f"#{task_id}: {labels.get(status, status)}")


@app.post("/task/{task_id}/move")
def task_move(task_id: int, to: Annotated[str, Form()], next: Annotated[str, Form()] = "/"):
    target = tasks.parse_day(to)
    if not target:
        return _redirect(next, f"⚠️ Can't understand date '{to}'")
    return _act(lambda c: tasks.move_task(c, task_id, target.isoformat()), next,
                f"#{task_id} moved to {'today' if target == tasks.today() else _short(target)}")


@app.post("/task/{task_id}/pin")
def task_pin(task_id: int, pinned: Annotated[str, Form()] = "1", next: Annotated[str, Form()] = "/"):
    on = pinned == "1"
    return _act(lambda c: tasks.set_pinned(c, task_id, on), next, f"#{task_id} {'pinned 📌' if on else 'unpinned'}")


@app.post("/task/{task_id}/remind")
def task_remind(task_id: int, when: Annotated[str, Form()], custom: Annotated[str, Form()] = "",
                note: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/"):
    if when == "custom":
        if not custom:
            return _redirect(next, "⚠️ Pick a date and time for the reminder")
        when = custom
    try:
        with get_db() as c:
            at = tasks.set_reminder(c, task_id, when, note=note)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        return _redirect(next, f"⚠️ {e}")
    return _redirect(next, f"⏰ #{task_id} reminder set for {_when(at)}" if at else f"#{task_id} reminder cleared")




def _uploads(files: list[UploadFile] | None) -> list[tuple[str, object]]:
    """Real uploads only (an empty <input type=file> still posts one nameless part)."""
    return [(f.filename, f.file) for f in files or [] if f is not None and f.filename]


@app.post("/task/{task_id}/update")
def task_add_update(task_id: int, text: Annotated[str, Form()] = "", files: Files = None,
                    next: Annotated[str, Form()] = "/"):
    ups = _uploads(files)

    def run(c):
        body = text.strip() or (("📎 Attached a document" if len(ups) == 1 else f"📎 Attached {len(ups)} documents")
                                if ups else "")
        uid = tasks.add_update(c, task_id, body)
        attachments.save_many(c, task_id, ups, update_id=uid)
    return _act(run, next, f"#{task_id}: update added" + (f" with {len(ups)} file(s)" if ups else ""))


# --------------------------------------------------------------------------- attachments

@app.post("/task/{task_id}/attachments")
def attachment_add(task_id: int, files: Files = None, next: Annotated[str, Form()] = "/"):
    ups = _uploads(files)
    if not ups:
        return _redirect(next, "⚠️ Choose a file first")
    return _act(lambda c: attachments.save_many(c, task_id, ups), next, f"📎 {len(ups)} file(s) attached to #{task_id}")


@app.get("/attachment/{aid}")
def attachment_get(aid: int, download: int = 0):
    with get_db() as c:
        try:
            a = attachments.get(c, aid)
        except LookupError:
            raise HTTPException(404, "File not found")
    path = attachments.path_of(a)
    if not path.is_file():
        raise HTTPException(404, "File is missing on disk")
    inline = a["mime"] in attachments.INLINE_TYPES and not download
    return FileResponse(path, media_type=a["mime"] if inline else "application/octet-stream",
                        filename=a["filename"], content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff"})  # no CSP sandbox: it breaks the PDF viewer


@app.post("/attachment/{aid}/delete")
def attachment_delete(aid: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: attachments.delete(c, aid), next, "File removed")


@app.post("/update/{update_id}/pin")
def update_pin(update_id: int, next: Annotated[str, Form()] = "/"):
    """Toggle 'pinned' on an update: pinned updates always show under the task."""
    try:
        with get_db() as c:
            tasks.pin_update(c, update_id)
            on = c.execute("SELECT pinned FROM task_updates WHERE id = ?", (update_id,)).fetchone()["pinned"]
    except LookupError as e:
        raise HTTPException(404, str(e))
    return _redirect(next, "📌 Update pinned" if on else "Update unpinned")


@app.post("/update/{update_id}/delete")
def update_delete(update_id: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: tasks.delete_update(c, update_id), next, "Update deleted")


# --------------------------------------------------------------------------- waiting for confirmation

@app.post("/task/{task_id}/confirmations")
def confirmation_add(task_id: int,
                     what: Annotated[str, Form()] = "",
                     waiting_on: Annotated[str, Form()] = "",
                     trigger_condition: Annotated[str, Form()] = "",
                     follow_up_date: Annotated[str, Form()] = "",
                     blocking: Annotated[str, Form()] = "",
                     files: Files = None,
                     next: Annotated[str, Form()] = "/"):
    """Track something this task is waiting to have confirmed. Work continues unless `blocking` is ticked."""
    block, ups = bool(blocking), _uploads(files)

    def run(c):
        cid = tasks.add_confirmation(c, task_id, what, waiting_on=waiting_on, trigger=trigger_condition,
                                     follow_up=follow_up_date, blocking=block)
        attachments.save_many(c, task_id, ups, confirmation_id=cid)
    return _act(run,
                next, f"⏳ #{task_id}: " + ("blocked until confirmed" if block else "confirmation tracked — work continues"))


@app.post("/confirmation/{cid}")
def confirmation_edit(cid: int,
                      what: Annotated[str, Form()] = "",
                      waiting_on: Annotated[str, Form()] = "",
                      trigger_condition: Annotated[str, Form()] = "",
                      follow_up_date: Annotated[str, Form()] = "",
                      blocking: Annotated[str, Form()] = "",
                      next: Annotated[str, Form()] = "/"):
    return _act(lambda c: tasks.update_confirmation(c, cid, what=what, waiting_on=waiting_on,
                                                    trigger=trigger_condition, follow_up=follow_up_date,
                                                    blocking=bool(blocking)),
                next, "Saved")


@app.post("/confirmation/{cid}/resolve")
def confirmation_resolve(cid: int, answer: Annotated[str, Form()] = "", files: Files = None,
                         next: Annotated[str, Form()] = "/"):
    ups = _uploads(files)

    def run(c):
        cf = tasks.get_confirmation(c, cid)
        tasks.resolve_confirmation(c, cid, answer)
        attachments.save_many(c, cf["task_id"], ups, confirmation_id=cid)
    return _act(run, next, "✅ Confirmed")


@app.post("/confirmation/{cid}/partial")
def confirmation_partial(cid: int, note: Annotated[str, Form()],
                         remaining: Annotated[str, Form()] = "",
                         follow_up_date: Annotated[str | None, Form()] = None,
                         files: Files = None,
                         next: Annotated[str, Form()] = "/"):
    ups = _uploads(files)

    def run(c):
        cf = tasks.get_confirmation(c, cid)
        tasks.partial_confirmation(c, cid, note, remaining, follow_up_date)
        attachments.save_many(c, cf["task_id"], ups, confirmation_id=cid)
    return _act(run, next,
                "◐ Partly confirmed — still waiting for the rest")


@app.post("/confirmation/{cid}/delete")
def confirmation_delete(cid: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: tasks.delete_confirmation(c, cid), next, "Removed")


@app.post("/confirmation/{cid}/cancel")
def confirmation_cancel(cid: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: tasks.cancel_confirmation(c, cid), next, "No longer waiting for that")


# --------------------------------------------------------------------------- milestones

@app.post("/task/{task_id}/merge")
def task_merge(task_id: int, other: Annotated[int, Form()], title: Annotated[str, Form()] = "",
               next: Annotated[str, Form()] = "/"):
    """Merge task `other` into this one (the other task is removed)."""
    return _act(lambda c: tasks.merge_tasks(c, task_id, other, title or None), next, f"🔀 Merged #{other} into #{task_id}")


@app.post("/task/{task_id}/milestones")
def milestones_add(task_id: int, text: Annotated[str, Form()] = "", target_date: Annotated[str, Form()] = "",
                   after: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/"):
    out = {}
    pos = None if after in ("", "end") else (0 if after == "start" else int(after))
    def go(c):
        out["n"] = len(milestones.add(c, task_id, text, target_date or None, pos))
    r = _act(go, next, "")
    return r if "n" not in out else _redirect(next, f"🏁 {out['n']} milestone(s) added")


@app.post("/task/{task_id}/milestones/order")
def milestones_order(task_id: int, ids: Annotated[str, Form()], next: Annotated[str, Form()] = "/"):
    """New order from drag and drop: ids='12,9,10,11'."""
    try:
        order = [int(x) for x in ids.split(",") if x.strip()]
    except ValueError:
        return _redirect(next, "⚠️ Bad milestone order")
    return _act(lambda c: milestones.reorder(c, task_id, order), next, "Milestone order saved")


@app.post("/task/{task_id}/milestones/copy")
def milestones_copy(task_id: int, from_task: Annotated[int, Form()], next: Annotated[str, Form()] = "/"):
    out = {}
    def go(c):
        out["n"] = len(milestones.copy_from(c, task_id, from_task))
    r = _act(go, next, "")
    return r if "n" not in out else _redirect(next, f"🏁 {out['n']} milestone(s) copied from #{from_task}")


@app.post("/milestone/{mid}/done")
def milestone_done(mid: int, done: Annotated[str, Form()] = "1", on: Annotated[str, Form()] = "",
                   next: Annotated[str, Form()] = "/"):
    out = {}
    def go(c):
        out["m"] = milestones.set_done(c, mid, done == "1", on or None)
    r = _act(go, next, "")
    if "m" not in out:
        return r
    m = out["m"]
    return _redirect(next, f"🏁 Done: {m['title']}" if m["done_at"] else f"Reopened: {m['title']}")


@app.post("/milestone/{mid}/edit")
def milestone_edit(mid: int, title: Annotated[str, Form()] = "", target_date: Annotated[str, Form()] = "",
                   done_date: Annotated[str, Form()] = "", warn_days: Annotated[str, Form()] = "",
                   next: Annotated[str, Form()] = "/"):
    try:
        wd = int(warn_days) if warn_days.strip() else None
    except ValueError:
        return _redirect(next, "⚠️ Warning days must be a number")
    return _act(lambda c: milestones.edit(c, mid, title=title, target_date=target_date, done_date=done_date,
                                          warn_days=wd), next, "Milestone saved")


@app.post("/milestone/{mid}/remind")
def milestone_remind(mid: int, at: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "",
                     clear: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/"):
    if clear or not at:
        return _act(lambda c: milestones.set_reminder(c, mid, None), next, "Milestone reminder cleared")
    return _act(lambda c: milestones.set_reminder(c, mid, at, note), next, f"🔔 Milestone reminder set for {_when(at.replace('T', ' '))}")


@app.post("/milestone/{mid}/move")
def milestone_move(mid: int, step: Annotated[int, Form()], next: Annotated[str, Form()] = "/"):
    return _act(lambda c: milestones.move(c, mid, step), next, "Milestone moved")


@app.post("/milestone/{mid}/delete")
def milestone_delete(mid: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: milestones.delete(c, mid), next, "Milestone deleted")


@app.get("/documents")
def documents_page(request: Request, q: str = "", kind: str = ""):
    """Every attached document, grouped by task."""
    with get_db() as c:
        files = attachments.library(c, q, kind)
        total = c.execute(f"SELECT COUNT(*) FROM attachments WHERE task_id IN (SELECT id FROM tasks WHERE {db.mine(c)})").fetchone()[0]
    groups: dict[int, dict] = {}
    for a in files:
        g = groups.setdefault(a["task_id"], {"id": a["task_id"], "title": a["task_title"],
                                             "status": a["task_status"], "files": []})
        g["files"].append(a)
    return _render(request, "documents.html", groups=list(groups.values()), count=len(files), total=total,
                   q=q, kind=kind, kinds=list(attachments.KINDS))


@app.get("/waiting")
def waiting_page(request: Request):
    """Every open confirmation grouped by who/what it's waiting on, plus recently confirmed ones."""
    with get_db() as c:
        items = tasks.open_confirmations(c)
        recent = tasks.rows(c, "SELECT cf.*, t.title FROM confirmations cf JOIN tasks t ON t.id = cf.task_id "
                               f"WHERE {db.mine(c, 't')} AND cf.status = 'confirmed' ORDER BY cf.resolved_at DESC LIMIT 15")
    groups: dict[str, list[dict]] = {}
    for x in items:
        groups.setdefault(x["waiting_on"] or "Not specified", []).append(x)
    return _render(request, "waiting.html", groups=groups, total=len(items), recent=recent)


@app.post("/roll-all")
def roll_all(next: Annotated[str, Form()] = "/"):
    with get_db() as c:
        n = tasks.roll_all(c)
    return _redirect(next, f"Rolled {n} task(s) into today")


@app.get("/task/{task_id}")
def task_edit(request: Request, task_id: int, next: str = "/"):
    with get_db() as c:
        t = tasks.get_task(c, task_id)
        if not t:
            raise HTTPException(404, "Task not found")
        events = tasks.task_events(c, task_id)
        updates = tasks.get_updates(c, task_id)
        confs = tasks.task_confirmations(c, task_id)
        t["updates"], t["confirms"] = updates, confs
        attachments.attach_files(c, [t])
        milestones.attach(c, [t])
        ms_sources = milestones.sources(c, task_id)
        from . import recurring
        repeat = recurring.for_task(c, task_id)
        timelog = timetrack.for_task(c, task_id)
        merge_opts = tasks.rows(c, f"SELECT id, title FROM tasks WHERE {db.mine(c)} AND id != ? AND status IN ('pending','in_progress','waiting','on_hold') "
                                   "ORDER BY plan_date DESC, id DESC LIMIT 100", (task_id,))
    return _render(request, "edit.html", t=t, events=events, updates=updates, confs=confs, next=next,
                   ms_sources=ms_sources, merge_opts=merge_opts, repeat=repeat, weekdays=WEEKDAYS,
                   timelog=timelog)


@app.post("/task/{task_id}")
def task_save(task_id: int,
              title: Annotated[str, Form()],
              plan_date: Annotated[str, Form()],
              description: Annotated[str, Form()] = "",
              priority: Annotated[str, Form()] = "medium",
              status: Annotated[str, Form()] = "pending",
              source: Annotated[str, Form()] = "planned",
              due_date: Annotated[str, Form()] = "",
              tags: Annotated[str, Form()] = "",
              remind_at: Annotated[str, Form()] = "",
              remind_note: Annotated[str, Form()] = "",
              pinned: Annotated[str, Form()] = "",
              next_step: Annotated[str, Form()] = "",
              next: Annotated[str, Form()] = "/"):
    try:
        with get_db() as c:
            tasks.update_task(c, task_id, title=title, description=description, priority=priority,
                              status=status, source=source, plan_date=plan_date, due_date=due_date,
                              tags=tags, remind_at=remind_at, remind_note=remind_note if remind_at else "",
                              pinned=bool(pinned), next_step=next_step)
    except LookupError:
        raise HTTPException(404, "Task not found")
    except ValueError as e:
        return _redirect(f"/task/{task_id}?{urlencode({'next': next})}", f"⚠️ {e}")
    return _redirect(next, f"Saved #{task_id}")


@app.post("/task/{task_id}/delete")
def task_delete(task_id: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: tasks.delete_task(c, task_id), next, f"Deleted #{task_id}")


# --------------------------------------------------------------------------- history / search / review

@app.get("/history")
def history_page(request: Request):
    with get_db() as c:
        days = tasks.history(c)
    return _render(request, "history.html", days=days)


@app.get("/search")
def search_page(request: Request, q: str = ""):
    with get_db() as c:
        found, notes = tasks.search(c, q)
        milestones.attach(c, found)
    return _render(request, "search.html", q=q, found=found, notes=notes)


@app.get("/review")
def review_page(request: Request, period: str = "week", start: str | None = None):
    period = "month" if period == "month" else "week"
    s, e = tasks.period_bounds(period, _iso(start) or tasks.today())
    prev_anchor = s - timedelta(days=1)
    next_anchor = e + timedelta(days=1)
    from . import report
    with get_db() as c:
        st = tasks.stats(c, s, e)
        rep = report.build(c, s, e)
        spent = timetrack.summary(c, s, e)
    return _render(request, "review.html", st=st, period=period, rep=rep, spent=spent,
                   prev=tasks.period_bounds(period, prev_anchor)[0].isoformat(),
                   next=next_anchor.isoformat())


# --------------------------------------------------------------------------- settings / notifications

@app.get("/settings")
def settings_page(request: Request):
    with get_db() as c:
        s = get_settings(c)
        recent = tasks.rows(c, "SELECT * FROM reminder_log WHERE user_id = ? ORDER BY id DESC LIMIT 15", (db.uid(c),))
        from . import push
        devices = push.devices(c)
    return _render(request, "settings.html", s=s, weekdays=WEEKDAYS, status=notify.channel_status(s),
                   smtp_ok=notify.smtp_configured(), devices=devices,
                   runs=jobs.next_runs(request.app.state.scheduler), recent=recent,
                   scheduler_on=request.app.state.scheduler is not None)


@app.post("/settings")
def settings_save(request: Request,
                  morning_time: Annotated[str, Form()],
                  eod_time: Annotated[str, Form()],
                  due_alert_time: Annotated[str, Form()],
                  plan_cutoff: Annotated[str, Form()],
                  updates_shown: Annotated[int, Form(ge=1, le=20)] = 3,
                  updates_more: Annotated[int, Form(ge=1, le=50)] = 5,
                  waiting_stale_days: Annotated[int, Form(ge=1, le=365)] = 14,
                  workdays: Annotated[list[str], Form()] = [],
                  notify_email: Annotated[str, Form()] = "",
                  notify_teams: Annotated[str, Form()] = "",
                  notify_macos: Annotated[str, Form()] = "",
                  notify_browser: Annotated[str, Form()] = "",
                  email_to: Annotated[str, Form()] = "",
                  teams_webhook: Annotated[str, Form()] = "",
                  clear_teams: Annotated[str, Form()] = ""):
    times = {"morning_time": morning_time, "eod_time": eod_time,
             "due_alert_time": due_alert_time, "plan_cutoff": plan_cutoff}
    bad = [k for k, v in times.items() if not TIME_RE.match(v)]
    if bad:
        return _redirect("/settings", f"⚠️ Invalid time for {', '.join(bad)} (use HH:MM)")
    days = [d for d in WEEKDAYS if d in workdays]
    if not days:
        return _redirect("/settings", "⚠️ Pick at least one workday")
    email_to = email_to.strip()
    for addr in filter(None, (a.strip() for a in email_to.replace(";", ",").split(","))):
        try:
            auth._clean_email(addr)
        except ValueError:
            return _redirect("/settings", f"⚠️ '{addr}' is not a valid email address")
    hook = teams_webhook.strip()
    if hook and not hook.startswith("https://"):
        return _redirect("/settings", "⚠️ The Teams webhook link must start with https://")
    values = {**times, "workdays": ",".join(days), "updates_shown": str(updates_shown),
              "updates_more": str(updates_more),
              "waiting_stale_days": str(waiting_stale_days), "email_to": email_to,
              "notify_email": "1" if notify_email else "0",
              "notify_teams": "1" if notify_teams else "0",
              "notify_macos": "1" if notify_macos and current_user()["role"] == "admin" else "0",
              "notify_browser": "1" if notify_browser else "0"}
    if hook:                      # blank = keep the saved link (it is never sent back to the page)
        values["teams_webhook"] = hook
    if clear_teams:
        values["teams_webhook"] = ""
    with get_db() as c:
        set_settings(c, values)
    return _redirect("/settings", "Settings saved")


@app.post("/settings/test")
def settings_test(channel: Annotated[str, Form()]):
    if channel not in notify.CHANNELS:
        raise HTTPException(400, "Unknown channel")
    with get_db() as c:
        settings = get_settings(c)
    res = notify.send(digest.test_message(), settings, channels=[channel])
    with get_db() as c:
        jobs.log_send(c, "test", channel, res)
    err = res[channel]
    return _redirect("/settings", f"✅ Test sent via {channel}" if err is None else f"⚠️ {channel} failed: {err}")


@app.post("/send-now")
def send_now(kind: Annotated[str, Form()], next: Annotated[str, Form()] = "/settings"):
    fn = {"morning": jobs.run_morning, "eod": jobs.run_eod, "due": jobs.run_due_alerts}.get(kind)
    if not fn:
        raise HTTPException(400, "Unknown digest")
    res = fn(force=True, user=current_user()["id"])
    if res is None:
        return _redirect(next, "Nothing to send")
    if not res:
        return _redirect(next, "⚠️ No channels enabled — tick one in Settings")
    errs = {k: v for k, v in res.items() if v}
    return _redirect(next, f"⚠️ Some channels failed: {errs}" if errs else f"✅ Sent {kind} via {', '.join(res)}")


@app.get("/preview/{kind}")
def preview(request: Request, kind: str):
    builders = {"morning": digest.morning, "eod": digest.eod}
    if kind not in builders:
        raise HTTPException(404)
    with get_db() as c:
        msg = builders[kind](c, tasks.today())
    return Response(notify.to_html(msg), media_type="text/html")


# --------------------------------------------------------------------------- export / backup

@app.get("/export")
def export_page(request: Request):
    return _render(request, "export.html")


@app.get("/export/{fmt}")
def export_download(fmt: str, start: str | None = None, end: str | None = None):
    stamp = datetime.now().strftime("%Y%m%d")
    with get_db() as c:
        if fmt == "json":
            body, mime = export.export_json(c), "application/json"
        elif fmt == "csv":
            body, mime = export.export_csv(c), "text/csv"
        elif fmt == "md":
            body, mime = export.export_markdown(c, _iso(start), _iso(end)), "text/markdown"
        else:
            raise HTTPException(404)
    return Response(body, media_type=f"{mime}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="workdiary-{stamp}.{fmt}"'})


@app.post("/backup")
def backup():
    require_admin()   # the backup is the whole database: everyone's diary
    path = export.backup_db()
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


# --------------------------------------------------------------------------- accounts: sign in, register, setup

def _client(request: Request) -> str:
    """The caller's address. Through a reverse proxy everyone looks local, so a forwarded request never is."""
    if request.headers.get("x-forwarded-for") or request.headers.get("forwarded"):
        return "proxied:" + (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return request.client.host if request.client else ""


def _signed_in(next_url: str, user_id: int, msg: str | None = None) -> RedirectResponse:
    with db.get_db() as c:
        token = auth.new_session(c, user_id)
    r = _redirect(next_url or "/", msg)
    r.set_cookie(COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                 secure=config.SECURE_COOKIES, path="/")
    return r


def _in_background(fn, *args) -> None:
    """Notifications about accounts must never slow down or break the page."""
    def run():
        try:
            fn(*args)
        except Exception:
            logging.getLogger("workdiary.web").exception("account notification failed")
    threading.Thread(target=run, daemon=True).start()


def _tell_admins_about(name: str, email: str) -> None:
    msg = digest.Message(kind="account", title=f"👤 New registration: {name}",
                         summary=f"{name} ({email}) asked for a Work Diary account. Approve or reject it in Users.",
                         sections=[digest.Section("Waiting for approval", [f"{name} · {email}"])],
                         link=config.BASE_URL.rstrip("/") + "/admin/users")
    with db.get_db() as c:
        admin_ids = [a["id"] for a in auth.admins(c)]
    for a in admin_ids:
        with db.get_db(a) as c:
            settings = get_settings(c)
        notify.send(msg, settings, channels=[ch for ch in notify.enabled_channels(settings)])


def _tell_user_approved(name: str, email: str) -> None:
    if not notify.smtp_configured():
        return
    msg = digest.Message(kind="account", title="✅ Your Work Diary account is approved",
                         summary=f"Hi {name}, you can sign in now with {email}.", link=config.BASE_URL)
    notify.send(msg, {"_account_email": email}, channels=["email"])


@app.get("/login")
def login_page(request: Request, next: str = "/"):
    return _render(request, "auth.html", mode="login", next=next)


@app.post("/login")
def login(request: Request, email: Annotated[str, Form()] = "", password: Annotated[str, Form()] = "",
          next: Annotated[str, Form()] = "/"):
    try:
        with db.get_db() as c:
            u = auth.authenticate(c, email, password, _client(request))
    except ValueError as e:
        return _render(request, "auth.html", mode="login", next=next, email=email, error=str(e))
    return _signed_in(next, u["id"])


def _send_reset(name: str, email: str, uid: int, token: str) -> None:
    """Email the link if email works on this server; otherwise ask the admins to help (they can set a password)."""
    if notify.smtp_configured():
        link = config.BASE_URL.rstrip("/") + "/reset/" + token
        msg = digest.Message(kind="account", title="🔑 Reset your Work Diary password",
                             summary=f"Hi {name}, open the link below within {auth.RESET_MINUTES} minutes to choose a new "
                                     "password. If you didn't ask for this, ignore this email; your password stays the same.",
                             link=link)
        res = notify.send(msg, {"_account_email": email}, channels=["email"])
        if not res.get("email"):
            return
    admin_msg = digest.Message(kind="account", title=f"🔑 {name} forgot their password",
                               summary=f"{name} ({email}) asked to reset their password"
                                       + ("" if notify.smtp_configured() else ", but email isn't set up on this server")
                                       + ". Set a temporary password for them in Users, and tell them.",
                               link=config.BASE_URL.rstrip("/") + "/admin/users")
    with db.get_db() as c:
        admin_ids = [a["id"] for a in auth.admins(c) if a["id"] != uid]
    for a in admin_ids:
        with db.get_db(a) as c:
            settings = get_settings(c)
        notify.send(admin_msg, settings, channels=notify.enabled_channels(settings))


@app.get("/forgot")
def forgot_page(request: Request):
    return _render(request, "auth.html", mode="forgot")


@app.post("/forgot")
def forgot(request: Request, email: Annotated[str, Form()] = ""):
    with db.get_db() as c:
        found = auth.request_reset(c, email, _client(request))
    if found:
        u, token = found
        _in_background(_send_reset, u["name"], u["email"], u["id"], token)
    # same answer whether or not the account exists
    return _render(request, "auth.html", mode="forgot-sent", email=email.strip())


def _no_leak(resp):
    # The token is in the address: never send it to other sites. (Not "no-referrer": with that, browsers send
    # "Origin: null" on the form post and the cross-site check refuses it.)
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/reset/{token}")
def reset_page(request: Request, token: str):
    with db.get_db() as c:
        u = auth.reset_user(c, token)
    return _no_leak(_render(request, "auth.html", mode="reset" if u else "reset-bad", token=token,
                            reset_name=u["name"] if u else ""))


@app.post("/reset/{token}")
def reset(request: Request, token: str, password: Annotated[str, Form()] = "", confirm: Annotated[str, Form()] = ""):
    try:
        with db.get_db() as c:
            auth.finish_reset(c, token, password, confirm)
    except LookupError:
        return _no_leak(_render(request, "auth.html", mode="reset-bad", token=""))
    except ValueError as e:
        with db.get_db() as c:
            u = auth.reset_user(c, token)
        return _no_leak(_render(request, "auth.html", mode="reset", token=token, reset_name=u["name"] if u else "",
                                error=str(e)))
    return _redirect("/login", "🔑 Password changed. Sign in with your new password.")


@app.get("/register")
def register_page(request: Request):
    return _render(request, "auth.html", mode="register")


@app.post("/register")
def register(request: Request, name: Annotated[str, Form()] = "", email: Annotated[str, Form()] = "",
             password: Annotated[str, Form()] = "", confirm: Annotated[str, Form()] = ""):
    try:
        with db.get_db() as c:
            auth.create_user(c, email, name, password, confirm=confirm)
    except ValueError as e:
        return _render(request, "auth.html", mode="register", name=name, email=email, error=str(e))
    _in_background(_tell_admins_about, name.strip(), email.strip().lower())
    return _render(request, "auth.html", mode="registered", name=name.strip())


@app.get("/setup")
def setup_page(request: Request):
    return _render(request, "auth.html", mode="setup", local=_is_local(_client(request)))


@app.post("/setup")
def setup(request: Request, name: Annotated[str, Form()] = "", email: Annotated[str, Form()] = "",
          password: Annotated[str, Form()] = "", confirm: Annotated[str, Form()] = ""):
    if not _is_local(_client(request)):
        raise HTTPException(403, "The first admin can only be created on the server itself (or: wd admin create)")
    try:
        with db.get_db() as c:
            uid = auth.create_first_admin(c, email, name, password, confirm)
    except ValueError as e:
        return _render(request, "auth.html", mode="setup", local=True, name=name, email=email, error=str(e))
    return _signed_in("/", uid, "Welcome! You're the admin, and your existing diary is in your account.")


@app.post("/logout")
def logout(request: Request):
    with db.get_db() as c:
        auth.end_session(c, request.cookies.get(COOKIE))
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(COOKIE, path="/")
    return r


@app.get("/account")
def account_page(request: Request):
    return _render(request, "account.html")


@app.post("/account/name")
def account_name(name: Annotated[str, Form()] = ""):
    me = current_user()
    try:
        with db.get_db() as c:
            auth.rename(c, me["id"], name)
    except ValueError as e:
        return _redirect("/account", f"⚠️ {e}")
    return _redirect("/account", "Name saved")


@app.post("/account/password")
def account_password(request: Request, current: Annotated[str, Form()] = "", new: Annotated[str, Form()] = "",
                     confirm: Annotated[str, Form()] = ""):
    me = current_user()
    try:
        with db.get_db() as c:
            auth.change_own_password(c, me["id"], current, new, confirm, request.cookies.get(COOKIE))
    except ValueError as e:
        return _redirect("/account", f"⚠️ {e}")
    return _redirect("/account", "Password changed. You've been signed out on other devices.")


# --------------------------------------------------------------------------- admin: users

@app.get("/admin/users")
def users_page(request: Request):
    require_admin()
    with db.get_db() as c:
        people = auth.list_users(c)
    return _render(request, "users.html", people=people)


@app.post("/admin/users/{user_id}/{action}")
def users_action(user_id: int, action: str, new_password: Annotated[str, Form()] = ""):
    me = require_admin()
    acts = {
        "approve": (lambda c: auth.approve(c, user_id, me["id"]), "approved"),
        "reject": (lambda c: auth.reject(c, user_id, me["id"]), "rejected"),
        "disable": (lambda c: auth.disable(c, user_id, me["id"]), "disabled; they're signed out"),
        "enable": (lambda c: auth.approve(c, user_id, me["id"]), "enabled"),
        "delete": (lambda c: auth.delete_registration(c, user_id, me["id"]), "registration deleted"),
        "make-admin": (lambda c: auth.set_role(c, user_id, "admin", me["id"]), "is now an admin"),
        "remove-admin": (lambda c: auth.set_role(c, user_id, "user", me["id"]), "is no longer an admin"),
        "password": (lambda c: auth.set_password(c, user_id, new_password), "has a new password; they're signed out"),
    }
    if action not in acts:
        raise HTTPException(404)
    fn, done = acts[action]
    try:
        with db.get_db() as c:
            u = fn(c) or auth.get_user(c, user_id)
    except LookupError:
        raise HTTPException(404, "User not found")
    except ValueError as e:
        return _redirect("/admin/users", f"⚠️ {e}")
    if action == "approve":
        _in_background(_tell_user_approved, u["name"], u["email"])
    return _redirect("/admin/users", f"{u['name']} {done}")


# --------------------------------------------------------------------------- browser notifications + installable app

@app.get("/sw.js")
def service_worker():
    """Served from the root so it controls the whole site (push notifications, install as an app)."""
    return FileResponse(HERE / "static" / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(HERE / "static" / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/push/key")
def push_key():
    from . import push
    return {"key": push.public_key()}


@app.post("/push/subscribe")
async def push_subscribe(request: Request):
    from . import push
    try:
        body = await request.json()
        ua = request.headers.get("user-agent", "")
        device = _device_name(ua)
        def save():
            with get_db() as c:
                push.subscribe(c, body.get("subscription") or {}, device)
                set_settings(c, {"notify_browser": "1"})
        await run_in_threadpool(save)
    except (ValueError, AttributeError) as e:
        return Response(f'{{"error": "{e}"}}', status_code=400, media_type="application/json")
    return {"ok": True, "device": device}


@app.post("/push/unsubscribe")
async def push_unsubscribe(request: Request):
    from . import push
    body = await request.json()
    def drop():
        with get_db() as c:
            push.unsubscribe(c, str(body.get("endpoint") or ""))
    await run_in_threadpool(drop)
    return {"ok": True}


@app.post("/push/device/{sub_id}/delete")
def push_device_delete(sub_id: int):
    from . import push
    with get_db() as c:
        push.remove_device(c, sub_id)
    return _redirect("/settings", "Browser removed from notifications")


def _device_name(ua: str) -> str:
    """'Chrome on Mac', 'Safari on iPhone'… for the Settings list."""
    ua_l = ua.lower()
    os_ = next((n for k, n in (("iphone", "iPhone"), ("ipad", "iPad"), ("android", "Android"),
                               ("mac os", "Mac"), ("windows", "Windows"), ("linux", "Linux")) if k in ua_l), "device")
    br = next((n for k, n in (("edg/", "Edge"), ("chrome/", "Chrome"), ("firefox/", "Firefox"),
                              ("safari/", "Safari")) if k in ua_l), "Browser")
    return f"{br} on {os_}"


# --------------------------------------------------------------------------- repeating tasks

@app.post("/task/{task_id}/repeat")
def task_repeat(task_id: int, kind: Annotated[str, Form()], days: Annotated[list[str], Form()] = [],
                month_day: Annotated[str, Form()] = "", until: Annotated[str, Form()] = "",
                next: Annotated[str, Form()] = "/"):
    from . import recurring
    if kind == "weekly":
        rule = ",".join(d for d in WEEKDAYS if d in days)
        if not rule:
            return _redirect(next, "⚠️ Tick at least one day of the week")
    elif kind == "monthly":
        rule = f"month:{month_day or 'x'}"
    else:
        rule = kind
    out = {}
    def go(c):
        out["label"] = recurring.set_repeat(c, task_id, rule, until)
    r = _act(go, next, "")
    return r if "label" not in out else _redirect(next, f"↻ #{task_id} repeats: {out['label']}")


@app.post("/task/{task_id}/repeat/stop")
def task_repeat_stop(task_id: int, next: Annotated[str, Form()] = "/"):
    from . import recurring
    return _act(lambda c: recurring.stop(c, task_id), next, f"#{task_id} stopped repeating")


@app.get("/repeating")
def repeating_page(request: Request):
    from . import recurring
    with get_db() as c:
        rules = recurring.list_rules(c)
    return _render(request, "repeating.html", rules=rules)


@app.post("/review/send")
def review_send(period: Annotated[str, Form()] = "week", start: Annotated[str, Form()] = ""):
    from . import report
    period = "month" if period == "month" else "week"
    s, e = tasks.period_bounds(period, _iso(start) or tasks.today())
    back = f"/review?period={period}&start={s.isoformat()}"
    with get_db() as c:
        msg = report.as_message(report.build(c, s, e))
        settings = get_settings(c)
    res = notify.send(msg, settings)
    if not res:
        return _redirect(back, "⚠️ No channels are switched on. Pick one in Settings.")
    errs = {k: v for k, v in res.items() if v}
    return _redirect(back, f"⚠️ Some channels failed: {errs}" if errs else f"✅ Status update sent via {', '.join(res)}")


# --------------------------------------------------------------------------- task templates

@app.post("/task/{task_id}/save-template")
def task_save_template(task_id: int, name: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/"):
    from . import tasktemplates
    return _act(lambda c: tasktemplates.save_from_task(c, task_id, name), next, "📋 Saved as a template")


@app.post("/templates/{tpl_id}/use")
def template_use(tpl_id: int, title: Annotated[str, Form()] = "", text: Annotated[str, Form()] = "",
                 day: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/"):
    title = title or text                       # from the add box: what you typed becomes the title
    from . import tasktemplates
    out = {}
    def go(c):
        out["id"] = tasktemplates.use(c, tpl_id, title, day or None)
    r = _act(go, next, "")
    return r if "id" not in out else _redirect(next, f"📋 Added #{out['id']} from the template")


@app.post("/templates/{tpl_id}/delete")
def template_delete(tpl_id: int, next: Annotated[str, Form()] = "/templates"):
    from . import tasktemplates
    return _act(lambda c: tasktemplates.delete(c, tpl_id), next, "Template deleted")


@app.get("/templates")
def templates_page(request: Request):
    from . import tasktemplates
    with get_db() as c:
        items = tasktemplates.list_all(c)
    return _render(request, "templates.html", items=items)


# --------------------------------------------------------------------------- week board

@app.get("/week")
def week_page(request: Request, start: str | None = None):
    from . import board
    with get_db() as c:
        wk = board.week(c, _iso(start) or tasks.today())
    here = f"/week?start={wk.start.isoformat()}"
    return _render(request, "week.html", wk=wk, here=here,
                   prev=(wk.start - timedelta(days=7)).isoformat(), next=(wk.start + timedelta(days=7)).isoformat())


@app.post("/week/move")
def week_move(task_id: Annotated[int, Form()], to: Annotated[str, Form()]):
    """Drag-and-drop on the week board (answers JSON; the Move menu uses /task/{id}/move instead)."""
    target = _iso(to)
    if not target:
        return JSONResponse({"ok": False, "msg": "⚠️ Not a date"}, 400)
    if target < tasks.today():
        return JSONResponse({"ok": False, "msg": "⚠️ Can't plan work on a past day"}, 400)
    try:
        with get_db() as c:
            t = tasks.get_task(c, task_id)
            if not t:
                return JSONResponse({"ok": False, "msg": "⚠️ Task not found"}, 404)
            if t["status"] not in ("pending", "in_progress", "waiting", "on_hold"):
                return JSONResponse({"ok": False, "msg": "⚠️ Only open tasks can be moved"}, 400)
            tasks.move_task(c, task_id, target.isoformat())
    except ValueError as e:
        return JSONResponse({"ok": False, "msg": f"⚠️ {e}"}, 400)
    label = "today" if target == tasks.today() else _short(target)
    return JSONResponse({"ok": True, "msg": f"#{task_id} moved to {label}"})


# --------------------------------------------------------------------------- time tracking

@app.post("/task/{task_id}/timer/start")
def timer_start(task_id: int, next: Annotated[str, Form()] = "/"):
    out = {}
    def go(c):
        out["stopped"] = timetrack.start(c, task_id)
    r = _act(go, next, "")
    if "stopped" not in out:
        return r
    return _redirect(next, f"⏱ Timer started on #{task_id}" + (f" (stopped “{out['stopped']}”)" if out["stopped"] else ""))


@app.post("/timer/stop")
def timer_stop(next: Annotated[str, Form()] = "/"):
    with get_db() as c:
        done = timetrack.stop(c)
    if not done:
        return _redirect(next, "No timer was running")
    return _redirect(next, f"⏱ Stopped: {timetrack.fmt(done['minutes'])} on “{done['title']}”")


@app.post("/task/{task_id}/time")
def time_log(task_id: int, duration: Annotated[str, Form()], day: Annotated[str, Form()] = "",
             note: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/"):
    out = {}
    def go(c):
        out["m"] = timetrack.log(c, task_id, duration, day or None, note)
    r = _act(go, next, "")
    return r if "m" not in out else _redirect(next, f"⏱ Logged {timetrack.fmt(out['m'])} on #{task_id}")


@app.post("/time/{entry_id}/edit")
def time_edit(entry_id: int, duration: Annotated[str, Form()], next: Annotated[str, Form()] = "/"):
    return _act(lambda c: timetrack.edit(c, entry_id, duration), next, "⏱ Time changed")


@app.post("/time/{entry_id}/delete")
def time_delete(entry_id: int, next: Annotated[str, Form()] = "/"):
    return _act(lambda c: timetrack.delete(c, entry_id), next, "Time entry deleted")
