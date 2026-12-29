"""`wd` command-line interface. Talks to the same SQLite DB as the web UI (safe to use while it runs).

Commands work on one person's diary: WD_USER=<email> if set, otherwise the first admin."""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Annotated, Optional

import typer

import getpass

from . import auth, config, db, digest, export, notify, tasks
from .db import get_settings, set_settings

app = typer.Typer(
    help="📓 Work Diary: plan your day, carry forward, quick-capture, reminders.\n\nRun `wd` alone to see today.",
    add_completion=False,
    no_args_is_help=False,
)
settings_app = typer.Typer(help="Show or change settings (times, channels).")
app.add_typer(settings_app, name="settings")
admin_app = typer.Typer(help="Accounts: create the first admin, approve registrations, reset passwords.")
app.add_typer(admin_app, name="admin")


def get_db():
    """A connection scoped to the CLI's account (WD_USER or the first admin)."""
    db.init_db()
    with db.get_db() as c:
        try:
            u = auth.owner_for_cli(c)
        except LookupError as e:
            typer.secho(str(e), fg="red", err=True)
            raise typer.Exit(1)
    return db.get_db(u["id"])

_MARK = {"pending": "[ ]", "in_progress": "[~]", "waiting": "[?]", "on_hold": "[=]", "done": "[x]", "dropped": "[-]"}
_PRIO = {"high": ("H", "red"), "medium": ("M", "yellow"), "low": ("L", "bright_black")}


# --------------------------------------------------------------------------- output helpers

def _day(token: str | None) -> date:
    if not token:
        return tasks.today()
    d = tasks.parse_day(token)
    if not d:
        raise typer.BadParameter(f"Can't understand date '{token}'")
    return d


def _task_line(t: dict, note: str = "") -> None:
    letter, color = _PRIO[t["priority"]]
    meta = []
    if t["status"] == "in_progress":
        meta.append(typer.style("in progress", fg="blue"))
    if t["status"] == "waiting":
        meta.append(typer.style("⛔ blocked", fg="magenta", bold=True))
    if t["status"] == "on_hold":
        meta.append(typer.style("⏸ on hold", fg="yellow", bold=True))
    if t["source"] == "unplanned":
        meta.append("⚡ came up")
    if t.get("due_date"):
        late = t["due_date"] < tasks.today().isoformat() and t["status"] in tasks.OPEN_STATUSES
        meta.append(typer.style(f"due {t['due_date']}", fg="red" if late else None))
    if t.get("carry_count"):
        meta.append(f"↩{t['carry_count']}×")
    if t.get("remind_at") and not t.get("reminded_at"):
        meta.append(f"⏰ {_when(t['remind_at'])}")
    if t.get("tags"):
        meta.append(" ".join("#" + x for x in t["tags"].split(",")))
    if note:
        meta.append(note)
    title = t["title"]
    if t["status"] in ("done", "dropped"):
        title = typer.style(title, dim=True)
    if t.get("pinned"):
        title = "📌 " + title
    line = f"  {t['id']:>4} {_MARK[t['status']]} {typer.style(letter, fg=color, bold=True)} {title}"
    if meta:
        line += "  " + typer.style(" · ", dim=True).join(meta)
    typer.echo(line)
    for cf in t.get("confirms", []):
        typer.secho(f"             ⏳ {'BLOCKED on' if cf['blocking'] else 'awaiting'}: {cf['what'] or 'confirmation'}"
                    + (f" — {cf['waiting_on']}" if cf["waiting_on"] else "")
                    + (f" ({cf['trigger_condition']})" if cf["trigger_condition"] else ""), fg="magenta")
    if t.get("ms_total"):
        cur = t.get("ms_current")
        typer.secho(f"             🏁 {t['ms_done']}/{t['ms_total']}" + (f" · next: {cur['title']}"
                    + (f" (target {cur['target_date']})" if cur["target_date"] else "") if cur else " · all done"),
                    fg="red" if t.get("ms_late") else "green")
    if t.get("next_step") and t["status"] in tasks.OPEN_STATUSES:
        typer.secho(f"             ➜ next: {t['next_step']}", fg="magenta")
    for u in t.get("pinned_updates", []):
        text = u["text"].replace("\n", " ")
        typer.echo("             " + typer.style(f"📌 {_when(u['at'])}", fg="yellow") + " "
                   + text[:110] + ("…" if len(text) > 110 else ""))
    for i, u in enumerate(t.get("recent_updates", [])):
        text = u["text"].replace("\n", " ")
        text = text[:110] + ("…" if len(text) > 110 else "")
        stamp = typer.style(f"💬 {_when(u['at'])}", fg="cyan" if i == 0 else "bright_black")
        typer.echo("             " + stamp + " " + (text if i == 0 else typer.style(text, dim=True)))
    if t.get("older_updates"):
        typer.secho(f"             … {len(t['older_updates'])} older — `wd show {t['id']}`", dim=True)


def _waiting_card(t: dict) -> None:
    """One open confirmation (from tasks.open_confirmations): what / who / when / follow-up."""
    letter, color = _PRIO[t["priority"]]
    flags = [typer.style(f"⏳ {tasks.waited(t['waiting_days'])}", fg="magenta")]
    if t["blocking"]:
        flags.insert(0, typer.style("⛔ task blocked", fg="magenta", bold=True))
    if t["followup_due"]:
        flags.append(typer.style("🔔 FOLLOW-UP DUE", fg="red", bold=True))
    elif t.get("follow_up_date"):
        flags.append(f"🔔 {t['follow_up_date']}")
    if t["stale"]:
        flags.append(typer.style(f"💤 quiet {t['idle_days']}d", fg="yellow"))
    typer.echo(f"  {t['task_id']:>4} {typer.style(letter, fg=color, bold=True)} {t['title']}  "
               + typer.style(f"[c{t['id']}] ", dim=True) + typer.style(" · ", dim=True).join(flags))
    for label, key in (("confirm", "what"), ("on", "waiting_on"), ("when", "trigger_condition")):
        if t.get(key):
            typer.echo(f"             {typer.style(label + ':', dim=True):<10} {t[key]}")
    if t.get("last_update"):
        typer.secho(f"             💬 {_when(t['last_update_at'])} {t['last_update'][:100]}", fg="cyan")


def _when(ts: str) -> str:
    d = date.fromisoformat(ts[:10])
    return ts[11:16] if d == tasks.today() else f"{d:%a %d %b} {ts[11:16]}"


def _section(title: str, items: list[dict], color: str, note_fn=None, empty: str = "") -> None:
    if not items and not empty:
        return
    typer.secho(f"\n{title} ({len(items)})", fg=color, bold=True)
    for t in items:
        _task_line(t, note_fn(t) if note_fn else "")
    if not items:
        typer.secho(f"  {empty}", dim=True)


def _ok(msg: str) -> None:
    typer.secho(msg, fg="green")


def _fail(msg: str) -> None:
    typer.secho(msg, fg="red", err=True)
    raise typer.Exit(1)


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context):
    db.init_db()
    if ctx.invoked_subcommand is None:
        ls(None)


# --------------------------------------------------------------------------- capture

def _capture(text: list[str], source, prio, tag, due, desc, day) -> None:
    if prio and prio not in tasks.PRIORITIES:
        _fail(f"--prio must be one of {', '.join(tasks.PRIORITIES)}")
    try:
        with get_db() as c:
            tid = tasks.capture(c, " ".join(text), source=source, base=_day(day), priority=prio,
                                extra_tags=",".join(tag or []), due=due, description=desc or "")
            t = tasks.get_task(c, tid)
    except ValueError as e:
        _fail(str(e))
    label = "planned" if t["source"] == "planned" else "⚡ came up"
    _ok(f"Added #{tid} ({label}, {t['plan_date']})")
    _task_line(t)


TextArg = Annotated[list[str], typer.Argument(help="Task text. Inline: !high !low #tag due:fri on:tomorrow @15:30")]
PrioOpt = Annotated[Optional[str], typer.Option("--prio", "-p", help="high | medium | low")]
TagOpt = Annotated[Optional[list[str]], typer.Option("--tag", "-t", help="Tag (repeatable)")]
DueOpt = Annotated[Optional[str], typer.Option("--due", "-d", help="today | tomorrow | fri | +3 | YYYY-MM-DD")]
DescOpt = Annotated[Optional[str], typer.Option("--desc", help="Longer description")]
DayOpt = Annotated[Optional[str], typer.Option("--on", help="Put it on another day (tomorrow, fri, YYYY-MM-DD)")]


@app.command()
def add(text: TextArg, prio: PrioOpt = None, tag: TagOpt = None, due: DueOpt = None, desc: DescOpt = None,
        on: DayOpt = None,
        plan: Annotated[bool, typer.Option("--plan", help="Count it as part of the plan")] = False,
        came_up: Annotated[bool, typer.Option("--came-up", "-u", help="Mark as 'came up today'")] = False):
    """Quick capture. Before your plan cutoff (default 11:00) it's 'planned', after it 'came up today'."""
    source = "planned" if plan else ("unplanned" if came_up else None)
    _capture(text, source, prio, tag, due, desc, on)


@app.command()
def plan(text: TextArg, prio: PrioOpt = None, tag: TagOpt = None, due: DueOpt = None, desc: DescOpt = None,
         on: DayOpt = None):
    """Add a task to the plan (today, or --on another day)."""
    _capture(text, "planned", prio, tag, due, desc, on)


# --------------------------------------------------------------------------- views

@app.command()
def ls(day: Annotated[Optional[str], typer.Argument(help="today | yesterday | fri | YYYY-MM-DD")] = None):
    """Show a day: overdue, pending from earlier, plan, done."""
    d = _day(day)
    with get_db() as c:
        v = tasks.day_view(c, d)
    typer.secho(f"📓 {d:%A %d %B %Y}" + ("  (today)" if v.is_today else ""), bold=True)
    if v.is_today:
        if v.waiting:
            typer.secho(f"\n⏳ WAITING FOR CONFIRMATION ({len(v.waiting)})", fg="magenta", bold=True)
            for t in v.waiting:
                _waiting_card(t)
        _section("⛔ BLOCKED UNTIL CONFIRMED", v.blocked, "magenta")
        _section("⏸  ON HOLD", v.on_hold, "yellow")
        _section("⚠️  OVERDUE", v.overdue, "red")
        _section("↩️  PENDING FROM EARLIER", v.carried, "yellow",
                 note_fn=lambda t: typer.style(_carried_note(t, d), fg="yellow"))
        _section("📋 TODAY", v.planned, "cyan", empty="Nothing planned. `wd plan \"…\"` to add.")
        _section("✅ DONE", v.done, "green")
        if v.carried:
            typer.secho("\n  Tip: `wd roll --all` brings everything pending into today.", dim=True)
    elif v.is_past:
        _section("✅ DONE", v.done, "green", empty="Nothing completed.")
        _section("📋 PLANNED, NOT DONE THAT DAY", v.planned, "cyan")
        _section("↪️  CARRIED FORWARD", v.moved_out, "bright_black", note_fn=lambda t: f"→ {t['moved_to']}")
    else:
        _section("📋 PLANNED", v.planned, "cyan", empty="Nothing planned.")
    if v.notes:
        typer.secho("\n📝 NOTES", bold=True)
        typer.echo("\n".join("  " + ln for ln in v.notes.splitlines()))


def _carried_note(t: dict, d: date) -> str:
    n = (d - date.fromisoformat(t["plan_date"])).days
    return "from yesterday" if n == 1 else f"{n} days old"


@app.command()
def show(task_id: int):
    """Show one task with its history."""
    with get_db() as c:
        t = tasks.get_task(c, task_id) or _fail(f"Task #{task_id} not found")
        events = tasks.task_events(c, task_id)
        updates = tasks.get_updates(c, task_id)
        from . import attachments
        files = attachments.for_task(c, task_id)
    _task_line(t)
    if t["description"]:
        typer.echo("\n" + "\n".join("    " + ln for ln in t["description"].splitlines()))
    if updates:
        typer.secho(f"\n  💬 UPDATES ({len(updates)}, newest first)", bold=True)
        for u in updates:
            typer.secho(f"    {'📌 ' if u['pinned'] else ''}{_when(u['at'])}  [u{u['id']}]", fg="yellow" if u["pinned"] else "cyan")
            typer.echo("\n".join("      " + ln for ln in u["text"].splitlines()))
    if files:
        typer.secho(f"\n  📎 DOCUMENTS ({len(files)})", bold=True)
        for a in files:
            typer.echo(f"    {a['filename']}  " + typer.style(f"{attachments.human_size(a['size'])} · "
                       f"{config.BASE_URL}/attachment/{a['id']}", dim=True))
    typer.secho(f"\n  planned for {t['plan_date']} (first: {t['original_date']}) · created {t['created_at']}", dim=True)
    for e in events:
        span = f" {e['from_date'] or ''} → {e['to_date']}" if e["to_date"] else ""
        typer.secho(f"    {e['at']}  {e['kind']}{span}", dim=True)


# --------------------------------------------------------------------------- status / carry-forward

IdsArg = Annotated[list[int], typer.Argument(help="Task id(s)")]


def _status(ids: list[int], status: str, label: str) -> None:
    with get_db() as c:
        for i in ids:
            try:
                tasks.set_status(c, i, status)
                _ok(f"#{i} {label}")
            except LookupError as e:
                typer.secho(str(e), fg="red")


@app.command()
def done(ids: IdsArg):
    """Mark task(s) done."""
    _status(ids, "done", "done ✓")


@app.command()
def start(ids: IdsArg):
    """Mark task(s) in progress."""
    _status(ids, "in_progress", "in progress")


@app.command()
def hold(ids: IdsArg):
    """Put task(s) on hold: off the daily plan until resumed (`wd start` or `wd undo`)."""
    _status(ids, "on_hold", "on hold ⏸")


@app.command()
def undo(ids: IdsArg):
    """Put task(s) back to pending."""
    _status(ids, "pending", "back to pending")


@app.command()
def drop(ids: IdsArg):
    """Drop task(s): won't do (kept in history)."""
    _status(ids, "dropped", "dropped")


@app.command()
def pin(ids: IdsArg):
    """Pin task(s): always at the top of Today until done."""
    with get_db() as c:
        for i in ids:
            try:
                tasks.set_pinned(c, i, True)
                _ok(f"#{i} pinned 📌")
            except LookupError as e:
                typer.secho(str(e), fg="red")


@app.command()
def unpin(ids: IdsArg):
    """Unpin task(s)."""
    with get_db() as c:
        for i in ids:
            try:
                tasks.set_pinned(c, i, False)
                _ok(f"#{i} unpinned")
            except LookupError as e:
                typer.secho(str(e), fg="red")


@app.command()
def remind(task_id: int,
           when: Annotated[list[str], typer.Argument(help="30m | 2h | 16:30 | 4pm | tomorrow 10am | fri 9:30 | none")],
           note: Annotated[Optional[str], typer.Option("--note", "-n", help="What to do at that time")] = None):
    """Set (or clear with 'none') a reminder:  wd remind 2 4pm -n 'Send UAT report to Radhe'"""
    try:
        with get_db() as c:
            at = tasks.set_reminder(c, task_id, " ".join(when), note=note)
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"⏰ #{task_id} reminder set for {at}" if at else f"#{task_id} reminder cleared")


# --------------------------------------------------------------------------- waiting for confirmation

FollowOpt = Annotated[Optional[str], typer.Option("--follow-up", "-f", help="When to chase: fri | +7 | YYYY-MM-DD")]
CidOpt = Annotated[Optional[int], typer.Option("--c", "-c", help="Which confirmation (c-number from `wd waiting`), "
                                                              "if the task has several")]


def _pick_confirmation(c, task_id: int, cid: int | None) -> dict:
    open_ = [x for x in tasks.task_confirmations(c, task_id) if x["status"] == "open"]
    if cid is not None:
        hit = [x for x in open_ if x["id"] == cid]
        return hit[0] if hit else _fail(f"#{task_id} has no open confirmation c{cid}")
    if not open_:
        _fail(f"#{task_id} isn't waiting for any confirmation")
    if len(open_) > 1:
        _fail(f"#{task_id} waits for {len(open_)} things — pick one with -c: "
              + ", ".join(f"c{x['id']} ({x['what'] or 'confirmation'})" for x in open_))
    return open_[0]


@app.command()
def wait(task_id: int,
         what: Annotated[str, typer.Option("--for", help="What needs confirming")] = "",
         on: Annotated[str, typer.Option("--on", help="Who / what it's waiting on")] = "",
         until: Annotated[str, typer.Option("--until", "--when", help="Trigger, e.g. 'after UAT'")] = "",
         follow_up: FollowOpt = None,
         block: Annotated[bool, typer.Option("--block", help="The task can't move until this is confirmed")] = False):
    """Track something a task is waiting to have confirmed. Work continues, unless you add --block.

    wd wait 12 --for 'Which IVR selection goes to the BOT' --on Ubona --until 'after UAT' -f +7"""
    try:
        with get_db() as c:
            cid = tasks.add_confirmation(c, task_id, what, waiting_on=on, trigger=until, follow_up=follow_up,
                                         blocking=block)
            t = next(x for x in tasks.open_confirmations(c) if x["id"] == cid)
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"⏳ #{task_id} " + ("is blocked until this is confirmed" if block else "— tracking it; the task stays on your plan"))
    _waiting_card(t)


@app.command()
def confirm(task_id: int, note: Annotated[Optional[list[str]], typer.Argument(help="What was confirmed")] = None,
            cid: CidOpt = None):
    """It got confirmed. A blocked task comes back to today's plan, in progress."""
    try:
        with get_db() as c:
            cf = _pick_confirmation(c, task_id, cid)
            tasks.resolve_confirmation(c, cf["id"], " ".join(note or []))
            t = tasks.attach_confirmations(c, tasks.attach_updates(c, [tasks.get_task(c, task_id)]))[0]
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"✅ #{task_id}: confirmed — {cf['what'] or 'confirmation'}")
    _task_line(t)


@app.command()
def partial(task_id: int, note: Annotated[list[str], typer.Argument(help="What got confirmed so far")],
            remaining: Annotated[Optional[str], typer.Option("--remaining", "-r", help="What's still awaited")] = None,
            follow_up: FollowOpt = None, cid: CidOpt = None):
    """Part of it got confirmed; log it and keep waiting for the rest."""
    try:
        with get_db() as c:
            cf = _pick_confirmation(c, task_id, cid)
            tasks.partial_confirmation(c, cf["id"], " ".join(note), remaining, follow_up)
            t = next(x for x in tasks.open_confirmations(c) if x["id"] == cf["id"])
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"◐ #{task_id} partly confirmed, still waiting for the rest")
    _waiting_card(t)


@app.command()
def unwait(task_id: int, cid: CidOpt = None,
           mistake: Annotated[bool, typer.Option("--mistake", help="Added by mistake: delete it completely")] = False):
    """Stop waiting for a confirmation: not needed any more (kept in history), or --mistake (deleted)."""
    try:
        with get_db() as c:
            cf = _pick_confirmation(c, task_id, cid)
            (tasks.delete_confirmation if mistake else tasks.cancel_confirmation)(c, cf["id"])
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"#{task_id}: " + ("removed" if mistake else "no longer waiting for") + f" {cf['what'] or 'that confirmation'}")


@app.command()
def merge(keep: Annotated[int, typer.Argument(help="Task to keep")],
          other: Annotated[int, typer.Argument(help="Task to merge into it (removed afterwards)")],
          title: Annotated[str | None, typer.Option("--title", help="Name for the combined task")] = None):
    """Merge one task into another:  wd merge 2 5 --title 'Ubona :: BOT + SIP trunking'"""
    try:
        with get_db() as c:
            tasks.merge_tasks(c, keep, other, title)
            t = tasks.get_task(c, keep)
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"🔀 Merged #{other} into #{keep}: {t['title']}")


@app.command("ms")
def ms_cmd(task_id: int, text: Annotated[list[str] | None, typer.Argument(help="Milestones: 'A -> B -> C'")] = None,
           target: Annotated[str | None, typer.Option("--target", "-t", help="Target date (when adding one)")] = None):
    """List a task's milestones, or add some:  wd ms 12 'Bot development -> SIP trunking -> Go live'"""
    from . import milestones
    try:
        with get_db() as c:
            if text:
                milestones.add(c, task_id, " ".join(text), target)
            tasks.get_task(c, task_id) or _fail(f"Task #{task_id} not found")
            info = milestones.summarize(milestones.for_task(c, task_id))
    except (LookupError, ValueError) as e:
        _fail(str(e))
    if not info["ms_total"]:
        typer.echo(f"#{task_id} has no milestones. Add some: wd ms {task_id} \"Testing -> UAT sign-off -> Go live\"")
        return
    typer.secho(f"🏁 #{task_id}: {info['ms_done']} of {info['ms_total']} done", bold=True)
    for m in info["milestones"]:
        box = typer.style("[x]", fg="green") if m["done_at"] else ("[>]" if m["is_current"] else "[ ]")
        when = (f"done {m['done_at'][:10]}" if m["done_at"]
                else (f"target {m['target_date']}" + (" — LATE" if m["late"] else "")) if m["target_date"] else "")
        typer.echo(f"  {box} {m['n']}. {m['title']}  " + typer.style(when, fg="red" if m["late"] else None, dim=not m["late"]))


@app.command("ms-done")
def ms_done(task_id: int, n: Annotated[int | None, typer.Argument(help="Milestone number (default: the next one)")] = None,
            on: Annotated[str | None, typer.Option("--on", help="Done date YYYY-MM-DD (default today)")] = None,
            undo: Annotated[bool, typer.Option("--undo", help="Mark it not done")] = False):
    """Tick a milestone done (or --undo):  wd ms-done 12   ·   wd ms-done 12 3 --on 2026-12-20"""
    from . import milestones
    try:
        with get_db() as c:
            info = milestones.summarize(milestones.for_task(c, task_id))
            if not info["ms_total"]:
                _fail(f"#{task_id} has no milestones")
            m = info["milestones"][n - 1] if n else info["ms_current"]
            if m is None:
                _fail("All milestones are already done")
            milestones.set_done(c, m["id"], not undo, on)
    except IndexError:
        _fail(f"#{task_id} has only {info['ms_total']} milestones")
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"🏁 #{task_id}: {'reopened' if undo else 'done'} — {m['title']}")


@app.command("pin-update")
def pin_update(update_id: Annotated[int, typer.Argument(help="Update id — shown as [uN] by `wd show`")],
               off: Annotated[bool, typer.Option("--off", help="Unpin")] = False):
    """Pin an update so it always shows under its task (ids from `wd show`)."""
    try:
        with get_db() as c:
            tid = tasks.pin_update(c, update_id, not off)
    except LookupError as e:
        _fail(str(e))
    _ok(f"#{tid}: update u{update_id} " + ("unpinned" if off else "📌 pinned"))


@app.command()
def attach(task_id: int, paths: Annotated[list[Path], typer.Argument(help="File(s) to attach", exists=True,
                                                                     dir_okay=False, readable=True)]):
    """Attach documents to a task:  wd attach 12 ~/Downloads/signoff.pdf"""
    from . import attachments
    handles = [open(pth, "rb") for pth in paths]
    try:
        with get_db() as c:
            attachments.save_many(c, task_id, [(pth.name, h) for pth, h in zip(paths, handles)])
    except (LookupError, ValueError) as e:
        _fail(str(e))
    finally:
        for h in handles:
            h.close()
    _ok(f"📎 {len(paths)} file(s) attached to #{task_id}")


@app.command()
def waiting():
    """Everything waiting for confirmation, grouped by who/what it's waiting on."""
    with get_db() as c:
        items = tasks.open_confirmations(c)
    if not items:
        typer.echo("Nothing is waiting on anyone. 🎉")
        return
    groups: dict[str, list[dict]] = {}
    for t in items:
        groups.setdefault(t["waiting_on"] or "Not specified", []).append(t)
    for who, group in groups.items():
        typer.secho(f"\n⏳ {who} ({len(group)})", fg="magenta", bold=True)
        for t in group:
            _waiting_card(t)


@app.command()
def update(task_id: int, text: Annotated[list[str], typer.Argument(help="Progress update text")]):
    """Add a progress update to a task (a pending task becomes in progress)."""
    try:
        with get_db() as c:
            tasks.add_update(c, task_id, " ".join(text))
            t = tasks.attach_updates(c, [tasks.get_task(c, task_id)])[0]
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"Update added to #{task_id}")
    _task_line(t)


@app.command()
def roll(ids: Annotated[Optional[list[int]], typer.Argument(help="Task id(s); omit with --all")] = None,
         all_: Annotated[bool, typer.Option("--all", "-a", help="Roll every pending task into today")] = False):
    """Roll pending task(s) from earlier days into today."""
    if not ids and not all_:
        _fail("Give task id(s) or --all")
    with get_db() as c:
        if all_:
            _ok(f"Rolled {tasks.roll_all(c)} task(s) into today")
            return
        for i in ids:
            try:
                tasks.roll_to_today(c, i)
                _ok(f"#{i} → today")
            except LookupError as e:
                typer.secho(str(e), fg="red")


@app.command()
def move(task_id: int, when: Annotated[str, typer.Argument(help="tomorrow | fri | +3 | YYYY-MM-DD")]):
    """Reschedule a task to another day."""
    d = _day(when)
    try:
        with get_db() as c:
            tasks.move_task(c, task_id, d.isoformat())
    except LookupError as e:
        _fail(str(e))
    _ok(f"#{task_id} moved to {d:%a %d %b}")


@app.command()
def edit(task_id: int,
         title: Annotated[Optional[str], typer.Option("--title")] = None,
         desc: DescOpt = None, prio: PrioOpt = None, due: DueOpt = None,
         tags: Annotated[Optional[str], typer.Option("--tags", help="Replace tags, e.g. 'billing,urgent'")] = None,
         remind: Annotated[Optional[str], typer.Option("--remind", help="30m | 2h | 16:30 | tomorrow 10am | YYYY-MM-DD HH:MM | none")] = None):
    """Edit task fields."""
    fields: dict = {}
    if title is not None:
        fields["title"] = title
    if desc is not None:
        fields["description"] = desc
    if prio is not None:
        fields["priority"] = prio
    if tags is not None:
        fields["tags"] = tags
    if due is not None:
        fields["due_date"] = "" if due == "none" else _day(due).isoformat()
    if remind is not None:
        try:
            fields["remind_at"] = tasks.parse_remind(remind) or ""
        except ValueError as e:
            _fail(str(e))
    if not fields:
        _fail("Nothing to change. See `wd edit --help`.")
    try:
        with get_db() as c:
            tasks.update_task(c, task_id, **fields)
            t = tasks.get_task(c, task_id)
    except (LookupError, ValueError) as e:
        _fail(str(e))
    _ok(f"Updated #{task_id}")
    _task_line(t)


@app.command()
def rm(task_id: int, yes: Annotated[bool, typer.Option("--yes", "-y")] = False):
    """Delete a task permanently (prefer `wd drop`, which keeps history)."""
    if not yes:
        typer.confirm(f"Delete #{task_id} permanently?", abort=True)
    try:
        with get_db() as c:
            tasks.delete_task(c, task_id)
    except LookupError as e:
        _fail(str(e))
    _ok(f"Deleted #{task_id}")


# --------------------------------------------------------------------------- notes / search / review

@app.command()
def note(text: Annotated[list[str], typer.Argument(help="Line to append to today's diary notes")]):
    """Append a timestamped line to today's diary notes."""
    with get_db() as c:
        tasks.append_note(c, tasks.today().isoformat(), " ".join(text))
    _ok("Noted.")


@app.command()
def search(query: Annotated[list[str], typer.Argument(help="Text, or #tag")]):
    """Search tasks and diary notes."""
    with get_db() as c:
        found, notes = tasks.search(c, " ".join(query))
    _section("TASKS", found, "cyan", note_fn=lambda t: f"on {t['plan_date']}", empty="No matching tasks.")
    if notes:
        typer.secho(f"\nNOTES ({len(notes)})", fg="cyan", bold=True)
        for n in notes:
            typer.secho(f"  {n['date']}", bold=True)
            typer.echo("\n".join("    " + ln for ln in n["notes"].splitlines()))


@app.command()
def history(n: Annotated[int, typer.Option("--days", "-n")] = 14):
    """Recent days: done / added / came up / left open."""
    with get_db() as c:
        days = tasks.history(c, n)
    typer.secho(f"{'day':<16}{'done':>6}{'added':>7}{'came up':>9}{'open':>6}  notes", bold=True)
    for d in days:
        typer.echo(f"{date.fromisoformat(d['d']):%a %d %b %Y}  {d['done']:>4}{d['added']:>7}{d['came_up']:>9}"
                   f"{d['left_open']:>6}  {(d['note'] or '').splitlines()[0][:50] if d['note'] else ''}")


@app.command()
def review(month: Annotated[bool, typer.Option("--month", "-m")] = False,
           at: Annotated[Optional[str], typer.Option("--at", help="Any date inside the period")] = None):
    """Weekly (default) or monthly completed-vs-pending summary."""
    s, e = tasks.period_bounds("month" if month else "week", _day(at))
    with get_db() as c:
        st = tasks.stats(c, s, e)
    typer.secho(f"{'Month' if month else 'Week'} {s:%d %b} – {e:%d %b %Y}", bold=True)
    rate = f"{st['completion_rate']}%" if st["completion_rate"] is not None else "—"
    typer.echo(f"  completed {st['done']} · added {st['added']} · came up {st['came_up']} · "
               f"still open {st['still_open']} · dropped {st['dropped']} · done-rate {rate}\n")
    for p in st["per_day"]:
        bar = typer.style("█" * p["done"], fg="green") + typer.style("░" * p["left_open"], fg="yellow")
        typer.echo(f"  {p['date']:%a %d}  {p['done']:>2} done {p['left_open']:>2} open  {bar}")
    if st["by_tag"]:
        typer.echo("\n  by tag: " + ", ".join(f"#{k} {v}" for k, v in st["by_tag"][:10]))


# --------------------------------------------------------------------------- notifications

@app.command("digest")
def digest_cmd(kind: Annotated[str, typer.Argument(help="morning | eod | due")] = "morning",
               send: Annotated[bool, typer.Option("--send", help="Actually send on enabled channels")] = False):
    """Preview (or --send) a digest."""
    from . import scheduler as jobs
    builders = {"morning": digest.morning, "eod": digest.eod}
    if kind == "due":
        with get_db() as c:
            items = tasks.open_due_by(c, tasks.today())
        msg = digest.due_alert(items) if items else None
    elif kind in builders:
        with get_db() as c:
            msg = builders[kind](c, tasks.today())
    else:
        _fail("kind must be morning, eod or due")
    if msg is None:
        typer.echo("Nothing due or overdue.")
        return
    typer.echo(notify.to_text(msg))
    if send:
        res = {"morning": jobs.run_morning, "eod": jobs.run_eod, "due": jobs.run_due_alerts}[kind](force=True)
        _print_results(res)


def _print_results(res: dict | None) -> None:
    if not res:
        typer.secho("No channels enabled — `wd settings set notify_teams 1` (or email/macos).", fg="yellow")
        return
    for ch, err in res.items():
        typer.secho(f"  {ch}: {'ok' if err is None else err}", fg="green" if err is None else "red")


@app.command("test-notify")
def test_notify(channel: Annotated[Optional[str], typer.Argument(help="email | teams | macos (default: all enabled)")] = None):
    """Send a test notification."""
    with get_db() as c:
        s = get_settings(c)
    chans = [channel] if channel else notify.enabled_channels(s)
    if channel and channel not in notify.CHANNELS:
        _fail("channel must be email, teams or macos")
    _print_results(notify.send(digest.test_message(), s, channels=chans))


@settings_app.callback(invoke_without_command=True)
def settings_show(ctx: typer.Context):
    """Show current settings."""
    if ctx.invoked_subcommand:
        return
    with get_db() as c:
        s = get_settings(c)
    for k, v in s.items():
        if k.startswith("_"):
            continue
        typer.echo(f"  {k:<16} {'(saved)' if k == 'teams_webhook' and v else v}")
    typer.secho("\n  channels:", dim=True)
    for ch, st in notify.channel_status(s).items():
        typer.secho(f"  {ch:<16} {st}", dim=True)


@settings_app.command("set")
def settings_set(key: str, value: str):
    """e.g. `wd settings set morning_time 09:30`, `wd settings set notify_teams 1`."""
    try:
        with get_db() as c:
            set_settings(c, {key: value})
    except ValueError as e:
        _fail(str(e))
    _ok(f"{key} = {value}")


# --------------------------------------------------------------------------- export / serve

@app.command("export")
def export_cmd(fmt: Annotated[str, typer.Option("--format", "-f", help="md | csv | json")] = "md",
               out: Annotated[Optional[Path], typer.Option("--out", "-o")] = None,
               since: Annotated[Optional[str], typer.Option("--since", help="md only: start date")] = None):
    """Export to Markdown / CSV / JSON (stdout or --out file)."""
    with get_db() as c:
        if fmt == "md":
            body = export.export_markdown(c, _day(since) if since else None)
        elif fmt == "csv":
            body = export.export_csv(c)
        elif fmt == "json":
            body = export.export_json(c)
        else:
            _fail("format must be md, csv or json")
    if out:
        out.write_text(body, encoding="utf-8")
        _ok(f"Wrote {out}")
    else:
        typer.echo(body)


@app.command()
def backup():
    """Copy the database to data/backups/ (keeps the newest 30)."""
    _ok(f"Backup: {export.backup_db()}")


@app.command()
def serve(host: Annotated[str, typer.Option()] = config.HOST,
          port: Annotated[int, typer.Option()] = config.PORT,
          no_scheduler: Annotated[bool, typer.Option("--no-scheduler", help="UI only, no reminders")] = False):
    """Run the web UI + reminder scheduler."""
    import socket
    import uvicorn
    # Check the port first: uvicorn starts the app (and the reminder scheduler) before binding, so a second
    # copy — e.g. the login agent while a terminal `wd serve` runs — must bail out before that happens.
    import time

    def port_free() -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            # same option uvicorn uses: a just-closed port (TIME_WAIT) is free; a listening one is not
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
                return True
            except OSError:
                return False

    # On a restart the old copy may still be shutting down: give it a few seconds before giving up.
    for _ in range(10):
        if port_free():
            break
        time.sleep(0.5)
    else:
        typer.secho(f"Port {port} is already in use — Work Diary is probably already running "
                    f"(http://localhost:{port}).", fg="yellow", err=True)
        raise typer.Exit(1)
    if no_scheduler:
        os.environ["WORKDIARY_NO_SCHEDULER"] = "1"
    typer.secho(f"📓 Work Diary on http://localhost:{port}  (data: {config.DB_PATH})", bold=True)
    uvicorn.run("workdiary.web:app", host=host, port=port, log_level="info")


# --------------------------------------------------------------------------- repeating tasks

@app.command("repeat")
def repeat_cmd(task_id: int,
               rule: Annotated[str, typer.Argument(help="day | weekday | mon,thu | month:15 | month:last | off")],
               until: Annotated[Optional[str], typer.Option("--until", help="last day, YYYY-MM-DD")] = None):
    """Make a task repeat:  wd repeat 7 mon   ·   wd repeat 7 month:last   ·   wd repeat 7 off"""
    from . import recurring
    try:
        with get_db() as c:
            if rule == "off":
                recurring.stop(c, task_id)
                _ok(f"#{task_id} stopped repeating")
                return
            _ok(f"↻ #{task_id} repeats: {recurring.set_repeat(c, task_id, rule, until)}")
    except (LookupError, ValueError) as e:
        _fail(str(e))


@app.command("template")
def template_cmd(action: Annotated[str, typer.Argument(help="list | save | use | delete")] = "list",
                 ref: Annotated[Optional[str], typer.Argument(help="save: task id · use/delete: template id")] = None,
                 name: Annotated[Optional[str], typer.Option("--name", "-n", help="save: template name · use: task title")] = None):
    """Task templates:  wd template · wd template save 7 -n 'Bot onboarding' · wd template use 2"""
    from . import tasktemplates
    try:
        with get_db() as c:
            if action == "list":
                for tp in tasktemplates.list_all(c):
                    typer.echo(f"  {tp['id']:>3}  {tp['name']}" + (f"  🏁 {' → '.join(tp['ms_list'])}" if tp["ms_list"] else ""))
            elif action == "save" and ref:
                _ok(f"📋 Saved template #{tasktemplates.save_from_task(c, int(ref), name or '')}")
            elif action == "use" and ref:
                _ok(f"📋 Added #{tasktemplates.use(c, int(ref), name or '')}")
            elif action == "delete" and ref:
                _ok(f"Deleted template {tasktemplates.delete(c, int(ref))}")
            else:
                _fail("Use: wd template [list] | save TASK_ID [-n NAME] | use TEMPLATE_ID [-n TITLE] | delete TEMPLATE_ID")
    except (LookupError, ValueError) as e:
        _fail(str(e))


# --------------------------------------------------------------------------- time tracking

@app.command("time")
def time_cmd(action: Annotated[str, typer.Argument(help="start | stop | log | show | status")] = "status",
             task_id: Annotated[Optional[int], typer.Argument()] = None,
             duration: Annotated[Optional[str], typer.Argument(help="log: 45m, 1h30m, 1.5h")] = None,
             note: Annotated[str, typer.Option("--note", "-n")] = "",
             day: Annotated[Optional[str], typer.Option("--day", help="log: YYYY-MM-DD (default today)")] = None):
    """Time tracking:  wd time start 7 · wd time stop · wd time log 7 45m -n "call with Ops" · wd time show 7"""
    from . import timetrack
    try:
        with get_db() as c:
            if action == "start" and task_id:
                stopped = timetrack.start(c, task_id)
                _ok(f"⏱ Timer started on #{task_id}" + (f" (stopped “{stopped}”)" if stopped else ""))
            elif action == "stop":
                done = timetrack.stop(c)
                _ok(f"⏱ Stopped: {timetrack.fmt(done['minutes'])} on “{done['title']}”" if done else "No timer was running")
            elif action == "log" and task_id and duration:
                _ok(f"⏱ Logged {timetrack.fmt(timetrack.log(c, task_id, duration, day, note))} on #{task_id}")
            elif action == "show" and task_id:
                info = timetrack.for_task(c, task_id)
                typer.echo(f"Total {timetrack.fmt(info['total'])}")
                for e in info["entries"]:
                    typer.echo(f"  {e['started_at'][:16]}  {timetrack.fmt(e['shown']):>7}  {e['note']}"
                               + ("  (running)" if not e["ended_at"] else ""))
            elif action == "status":
                r = timetrack.running(c)
                typer.echo(f"⏱ {timetrack.fmt(r['elapsed'])} on #{r['task_id']} {r['title']}" if r else "No timer running")
            else:
                _fail("Use: wd time [status] | start ID | stop | log ID 45m [-n NOTE] [--day DATE] | show ID")
    except (LookupError, ValueError) as e:
        _fail(str(e))


# --------------------------------------------------------------------------- accounts

def _ask_password() -> str:
    pw = getpass.getpass("Password (min 8 characters): ")
    if pw != getpass.getpass("Password again: "):
        _fail("The two passwords don't match")
    return pw


@admin_app.command("create")
def admin_create(email: Annotated[str, typer.Option(prompt=True)],
                 name: Annotated[str, typer.Option(prompt=True)]):
    """Create the first (super) admin. Existing tasks, notes and settings move into this account."""
    db.init_db()
    try:
        with db.get_db() as c:
            uid = auth.create_first_admin(c, email, name, _ask_password())
            n = c.execute("SELECT COUNT(*) FROM tasks WHERE user_id = ?", (uid,)).fetchone()[0]
    except ValueError as e:
        _fail(str(e))
    _ok(f"Admin {email} created; {n} existing task(s) are now in this account. Sign in at {config.BASE_URL}")


@admin_app.command("users")
def admin_users():
    """List accounts."""
    db.init_db()
    with db.get_db() as c:
        for u in auth.list_users(c):
            typer.echo(f"  #{u['id']:<3} {u['status']:<9} {u['role']:<6} {u['email']:<34} {u['name']}  "
                       f"({u['task_count']} tasks)")


def _admin_act(email: str, fn, done: str):
    db.init_db()
    try:
        with db.get_db() as c:
            u = auth.by_email(c, email)
            if not u:
                _fail(f"No account for {email}")
            admin = auth.owner_for_cli(c)
            fn(c, u["id"], admin["id"])
    except (ValueError, LookupError) as e:
        _fail(str(e))
    _ok(f"{email} {done}")


@admin_app.command("approve")
def admin_approve(email: str):
    """Approve a registration (or re-enable a disabled account)."""
    _admin_act(email, auth.approve, "approved")


@admin_app.command("reject")
def admin_reject(email: str):
    """Reject a pending registration."""
    _admin_act(email, auth.reject, "rejected")


@admin_app.command("disable")
def admin_disable(email: str):
    """Disable an account (signs it out; the diary is kept)."""
    _admin_act(email, auth.disable, "disabled")


@admin_app.command("make-admin")
def admin_make(email: str):
    """Give an active account admin rights."""
    _admin_act(email, lambda c, u, by: auth.set_role(c, u, "admin", by), "is now an admin")


@admin_app.command("password")
def admin_password(email: str):
    """Set a new password for an account (signs it out everywhere)."""
    pw = _ask_password()
    _admin_act(email, lambda c, u, by: auth.set_password(c, u, pw), "has a new password")


@app.command("open")
def open_cmd():
    """Open the web UI in your browser."""
    import webbrowser
    webbrowser.open(config.BASE_URL)
