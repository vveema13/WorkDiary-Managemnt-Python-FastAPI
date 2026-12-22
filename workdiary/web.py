"""FastAPI web UI (server-rendered HTML forms, no JS build) + embedded reminder scheduler."""
from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import milestones, attachments, db, digest, export, notify, scheduler as jobs, tasks
from .db import get_db, get_settings, set_settings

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
templates.env.globals.update(age=_age, today_iso=lambda: date.today().isoformat())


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


_LIVE = "t.status IN ('pending','in_progress','waiting')"


def _render(request: Request, name: str, **ctx):
    with get_db() as c:  # header badge + autocomplete for the "waiting on" field, on every page
        t = tasks.today().isoformat()
        nav = {
            "nav_waiting": c.execute(f"SELECT COUNT(*) FROM confirmations cf JOIN tasks t ON t.id = cf.task_id "
                                     f"WHERE cf.status = 'open' AND {_LIVE}").fetchone()[0],
            "nav_followups": c.execute(f"SELECT COUNT(*) FROM confirmations cf JOIN tasks t ON t.id = cf.task_id "
                                       f"WHERE cf.status = 'open' AND {_LIVE} AND cf.follow_up_date <= ?",
                                       (t,)).fetchone()[0],
            "wait_on_opts": tasks.waiting_on_options(c),
        }
    return templates.TemplateResponse(
        request, name, {"msg": request.query_params.get("msg"), "here": _here(request), **nav, **ctx})


# --------------------------------------------------------------------------- day / capture

@app.get("/")
def day_page(request: Request, d: str | None = None):
    day = _iso(d) or tasks.today()
    with get_db() as c:
        v = tasks.day_view(c, day)
        src = tasks.default_source(c)
    return _render(request, "day.html", v=v, default_source=src,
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
    labels = {"done": "Done ✓", "in_progress": "In progress", "pending": "To do", "dropped": "Dropped"}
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
        total = c.execute("SELECT COUNT(*) FROM attachments").fetchone()[0]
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
                               "WHERE cf.status = 'confirmed' ORDER BY cf.resolved_at DESC LIMIT 15")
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
        merge_opts = tasks.rows(c, "SELECT id, title FROM tasks WHERE id != ? AND status IN ('pending','in_progress','waiting') "
                                   "ORDER BY plan_date DESC, id DESC LIMIT 100", (task_id,))
    return _render(request, "edit.html", t=t, events=events, updates=updates, confs=confs, next=next,
                   ms_sources=ms_sources, merge_opts=merge_opts)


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
    with get_db() as c:
        st = tasks.stats(c, s, e)
    return _render(request, "review.html", st=st, period=period,
                   prev=tasks.period_bounds(period, prev_anchor)[0].isoformat(),
                   next=next_anchor.isoformat())


# --------------------------------------------------------------------------- settings / notifications

@app.get("/settings")
def settings_page(request: Request):
    with get_db() as c:
        s = get_settings(c)
        recent = tasks.rows(c, "SELECT * FROM reminder_log ORDER BY id DESC LIMIT 15")
    return _render(request, "settings.html", s=s, weekdays=WEEKDAYS, status=notify.channel_status(),
                   runs=jobs.next_runs(request.app.state.scheduler), recent=recent,
                   scheduler_on=request.app.state.scheduler is not None)


@app.post("/settings")
def settings_save(request: Request,
                  morning_time: Annotated[str, Form()],
                  eod_time: Annotated[str, Form()],
                  due_alert_time: Annotated[str, Form()],
                  plan_cutoff: Annotated[str, Form()],
                  updates_shown: Annotated[int, Form(ge=1, le=20)] = 3,
                  waiting_stale_days: Annotated[int, Form(ge=1, le=365)] = 14,
                  workdays: Annotated[list[str], Form()] = [],
                  notify_email: Annotated[str, Form()] = "",
                  notify_teams: Annotated[str, Form()] = "",
                  notify_macos: Annotated[str, Form()] = ""):
    times = {"morning_time": morning_time, "eod_time": eod_time,
             "due_alert_time": due_alert_time, "plan_cutoff": plan_cutoff}
    bad = [k for k, v in times.items() if not TIME_RE.match(v)]
    if bad:
        return _redirect("/settings", f"⚠️ Invalid time for {', '.join(bad)} (use HH:MM)")
    days = [d for d in WEEKDAYS if d in workdays]
    if not days:
        return _redirect("/settings", "⚠️ Pick at least one workday")
    with get_db() as c:
        set_settings(c, {**times, "workdays": ",".join(days), "updates_shown": str(updates_shown),
                         "waiting_stale_days": str(waiting_stale_days),
                         "notify_email": "1" if notify_email else "0",
                         "notify_teams": "1" if notify_teams else "0",
                         "notify_macos": "1" if notify_macos else "0"})
    if request.app.state.scheduler:
        jobs.apply_schedule(request.app.state.scheduler)
    return _redirect("/settings", "Settings saved — schedule updated")


@app.post("/settings/test")
def settings_test(channel: Annotated[str, Form()]):
    if channel not in notify.CHANNELS:
        raise HTTPException(400, "Unknown channel")
    res = notify.send(digest.test_message(), channels=[channel])
    with get_db() as c:
        jobs.log_send(c, "test", channel, res)
    err = res[channel]
    return _redirect("/settings", f"✅ Test sent via {channel}" if err is None else f"⚠️ {channel} failed: {err}")


@app.post("/send-now")
def send_now(kind: Annotated[str, Form()], next: Annotated[str, Form()] = "/settings"):
    fn = {"morning": jobs.run_morning, "eod": jobs.run_eod, "due": jobs.run_due_alerts}.get(kind)
    if not fn:
        raise HTTPException(400, "Unknown digest")
    res = fn(force=True)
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
    path = export.backup_db()
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")
