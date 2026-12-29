# 📓 Work Diary

A personal, local-first work diary and task tracker. You plan the day, pending work carries forward, you quick-capture
what comes up, and it sends reminders by **email**, **Microsoft Teams** and **macOS notifications**.

```
wd add 'Prod: payment webhook failing !high #incident @16:30'
```

**Changing the code?** Start with the developer guide: [docs/DEVELOPER.md](docs/DEVELOPER.md). It's written for PHP
developers who are new to Python.

---

## A. Stack & architecture

| Layer | Choice | Why |
|---|---|---|
| Language | **Python 3.10+** | Batteries included (`smtplib`, `sqlite3`, `csv`, `json`), easy to maintain |
| Web | **FastAPI + Jinja2**, plain HTML forms | Server-rendered pages: no JS build, no node_modules. Works offline |
| DB | **SQLite** (one file, WAL mode) | Zero setup, easy to back up, safe for the CLI and the server to share |
| CLI | **Typer** (`wd`) | One-line capture from any terminal |
| Scheduler | **APScheduler** (inside the server process) | Cron-style triggers, misfire handling, reschedules live when settings change |
| Always-on | **macOS LaunchAgent** | Starts at login, restarts on crash, no Docker |
| Notifications | `smtplib` / Teams Workflows webhook / `osascript` | All free, with no SDKs |

```
             ┌───────────── wd serve (one process, started by launchd) ─────────────┐
 Browser ───▶│  FastAPI (web.py) ──┐                                               │
             │                     ├──▶ tasks.py (core logic) ──▶ SQLite data/*.db │
 Terminal ──▶│  wd CLI (cli.py) ───┘          ▲                                    │
  (separate  │                                │                                    │
  process)   │  APScheduler (scheduler.py) ───┘                                    │
             │   ├ 09:00 morning digest ─┐                                         │
             │   ├ 11:00 due/overdue     ├─▶ digest.py (build) ─▶ notify.py (send) │
             │   ├ 18:00 end of day      │       ├─ Email: SMTP or Power Automate  │
             │   ├ every 1 min task ⏰ ──┘       ├─ Teams: Workflows webhook       │
             │   └ 23:30 nightly backup          └─ macOS: osascript               │
             └─────────────────────────────────────────────────────────────────────┘
```

**How the reminders stay reliable**

- Every send goes into `reminder_log`. A digest that already went out today is never sent again, even after a restart or a catch-up run.
- **Sleep:** jobs have a 3-hour misfire grace. If your Mac sleeps at 9:00 and wakes at 10:30, the morning digest still goes out.
- **Reboot:** on startup, `catch_up()` sends any digest whose time passed in the last 3 hours and that hasn't gone out yet.
- **Channel failures:** each channel fails on its own, so a broken SMTP login doesn't block Teams. A failed digest isn't marked as sent, so a later run tries it again.
- **Per-task reminders:** a task is marked reminded *before* sending, so a failing channel can't fire it again every minute.

## B. Data model

```
tasks          id, title, description, priority(high|medium|low), status(pending|in_progress|done|dropped),
               tags (csv), source(planned|unplanned = "came up"), plan_date (the day it sits on),
               original_date, carry_count, due_date, remind_at, reminded_at,
               created_at, updated_at, completed_at
task_events    id, task_id, at, kind(created|rolled|rescheduled|pending|in_progress|done|dropped), from_date, to_date
task_updates   id, task_id, at, text        ← progress log; the newest is shown under the task
day_entries    date (PK), notes, updated_at        ← the free-text diary for each day
reminder_log   id, kind(morning|eod|due|task|test), ref, sent_at, channels, ok, error
settings       key, value   (notify_email/teams/macos, morning_time, eod_time, due_alert_time, workdays, plan_cutoff)
```

The model rests on one idea: **a task sits on exactly one day (`plan_date`)**. Carry-forward moves it to a later day
(`carry_count += 1`) and records a `task_events` row. That means:

- **Today's view** has four groups. *Overdue* is open with `due_date < today`. *Pending from earlier* is open with `plan_date < today`. *Today's plan* is `plan_date = today`. *Done today* is `completed_at = today`.
- **Past days stay honest.** They show what was done that day, what was left open, and what was carried forward (from `task_events`).

Secrets (SMTP password, webhook URLs) stay in `.env`. They never go in the DB.

## C. Build plan

| Phase | Scope | Status |
|---|---|---|
| **1. MVP** | Daily plan, add/edit/complete, priorities/tags/due dates, quick capture (web and CLI) with inline syntax, "came up today", carry-forward (roll one or all, reschedule, drop), diary notes | ✅ built |
| **2. Reminders** | Morning digest, EOD summary, due/overdue alerts, per-task remind-at. Email (SMTP or webhook), Teams, macOS. Configurable times and workdays, dedupe, catch-up, launchd | ✅ built |
| **3. Review & data** | History, search (text and `#tag`), weekly/monthly review, JSON/CSV/Markdown export, nightly backups | ✅ built |
| Later (optional) | Recurring tasks · global hotkey capture (Raycast/Alfred calling `wd add`) · Teams/Outlook via Microsoft Graph · menu-bar app | ideas |

## D. Notification setup

### Microsoft Teams (recommended, works with any M365 account)
The old "Incoming Webhook" connectors are being retired. Use **Workflows**:

1. In Teams, open the channel (or a chat) → **⋯** → **Workflows**.
2. Pick **"Post to a channel when a webhook request is received"** (or *"Send webhook alerts to a chat"*).
3. Name it, choose the team/channel, then **Add workflow** → copy the URL.
4. Paste the URL in **Settings › Teams webhook link**, tick **Teams**, Save, then **Send test**.
   Each person adds their own link. (`TEAMS_WEBHOOK_URL` in `.env` is only copied into the first admin's settings
   when an old single-user diary is upgraded.)

Messages arrive as Adaptive Cards (title, summary, one section per group).

### Email: option 1, Office 365 SMTP
```
EMAIL_TRANSPORT=smtp
SMTP_HOST=smtp.office365.com
SMTP_PORT=587
SMTP_USER=you@company.com
SMTP_PASSWORD=...
EMAIL_FROM=you@company.com
```
The mail server is shared by everyone on the server. Each person's notifications go to the email they sign in with,
or to the address they put in **Settings › Email to**.
⚠️ Many tenants **turn off SMTP AUTH**, and Microsoft is retiring basic-auth SMTP for Exchange Online. If **Send test**
fails with `535 5.7.139` / `5.7.3 Authentication unsuccessful`, ask IT to enable *Authenticated SMTP* for your mailbox,
or use option 2.

### Email: option 2, Power Automate "send mail for me" (no SMTP needed)
Set `EMAIL_TRANSPORT=webhook`. The app then POSTs JSON `{to, subject, html, text}` to `EMAIL_WEBHOOK_URL`.

1. In Power Automate, create an **Instant cloud flow** with an HTTP trigger. Use *"When an HTTP request is received"* if your licence has it; if not, use the Teams Workflows *"When a Teams webhook request is received"* trigger.
2. Add the action **Office 365 Outlook → Send an email (V2)**. Set To = `triggerBody()?['to']`, Subject = `triggerBody()?['subject']`, Body = `triggerBody()?['html']`.
3. Save, then copy the trigger URL into `EMAIL_WEBHOOK_URL`.

The mail is sent from your own mailbox, with no SMTP and no password in `.env`.

### Email: option 3, any other SMTP (Gmail App Password, Brevo/Mailjet free tier…)
Change `SMTP_HOST`/`SMTP_PORT`/user/password. Port 465 uses implicit SSL; anything else uses STARTTLS.

### Browser notifications (desktop and phone)
No setup apart from one click. Open **Settings → Browser notifications → Turn on in this browser**, allow the
browser's prompt, then press **Send test**. Do it once on each computer or phone you use. **Remove** takes a
device off the list.
- They arrive while the browser is running, even if the Work Diary tab is closed.
- **Android (Chrome):** works on the phone as it is.
- **iPhone/iPad:** Apple only allows it for an *installed* app served over **https**. On a phone at home
  over `http://` it won't work. It will once the app runs on a server with https (see "Running it on a server").
- A copy sent to a browser that was uninstalled or reset fails quietly, and that browser is removed from the list.

### Install as an app (PWA)
Chrome/Edge on a computer: the **install icon** in the address bar (or ⋮ → *Install Work Diary*) opens it in its own
window with its own Dock icon. Phone: browser menu → **Add to Home Screen**. It is the same site, so all data stays
on the server and nothing works offline.

### macOS notifications
On by default, with no setup. They show up as coming from "Script Editor". If they don't appear, enable notifications
for it in **System Settings → Notifications**.

*(Not built in: Microsoft Graph `sendMail` / Teams chat API. They need an Entra app registration and admin consent, which is too heavy for a personal tool.)*

## E. Code map

```
workdiary/
  config.py      paths, .env loading
  db.py          schema, connections, settings
  tasks.py       ★ core: capture parsing, CRUD, carry-forward, day views, search, stats
  auth.py        accounts, passwords, sessions, approval
  milestones.py  milestones · attachments.py documents
  recurring.py   repeating tasks · tasktemplates.py templates · report.py status update
  board.py       week board · timetrack.py timers and time logged
  push.py        browser (Web Push) notifications
  digest.py      builds morning / EOD / due / per-task messages (channel-agnostic)
  notify.py      renders + sends: browser push, email (SMTP/webhook), Teams Adaptive Card, macOS
  scheduler.py   jobs, dedupe log, catch-up, APScheduler wiring
  export.py      JSON / CSV / Markdown export, SQLite backup
  web.py         FastAPI routes
  cli.py         `wd` command
  templates/, static/   HTML + CSS
scripts/setup.sh, scripts/install-launchd.sh
tests/           pytest (core logic, scheduler dedupe, web routes)
```

## Waiting for confirmation
Often only **one part** of a task waits on someone else (for example "which IVR selection goes to the BOT, after UAT") while you keep working on the rest. On the task, open **⋯ → Waiting for a confirmation…** (or run `wd wait`), then fill in **what** needs confirming, **who** it's waiting on, **when** it should happen and an optional **follow-up date**.
- **Default: work continues.** The task keeps its status and stays on Today's plan, with a purple **⏳ Awaiting: …** line under it. The item also shows in the **Awaiting confirmation** panel on the right.
- **Tick "This blocks the task"** only when you really can't continue. The task then moves to **Blocked until confirmed** (red). It isn't carried forward, and it comes back to Today, in progress, when the last blocking item is confirmed.
- **On hold** is for pausing a task yourself, with nobody to wait on. Pick it from the status button (or More › Put on hold, or `wd hold 12`). The task moves to the **On hold** section: it isn't carried forward, overdue or repeated, and its timer stops. **Resume** (or starting its timer) puts it back on today's plan without counting as a carry-forward.
- A task can wait on several things. Each one has its own **✓ Confirmed** (with an optional answer), **Partly** (log what's confirmed, narrow down what's left) and **⋯** (edit, or "not needed any more").
- **Added one by mistake?** Click **✕** on the line or card → **Remove — added by mistake** (deleted completely), or **Not needed any more** (closed, kept in history). CLI: `wd unwait 12 --mistake`.
- When a follow-up date is due you get one alert per day, the card turns red, and the Waiting count in the header turns red. An item quiet for 14 days is flagged "quiet" (change the number in Settings). **Waiting** in the top menu groups everything by person.

## F. Setup & usage

### Install (once)
```bash
cd ~/Projects/workdiary
./scripts/setup.sh                       # venv + install + .env + database
echo 'export PATH="$HOME/Projects/workdiary/.venv/bin:$PATH"' >> ~/.zshrc && source ~/.zshrc
```

### Run
```bash
wd serve                                 # try it: http://localhost:8765 (Ctrl-C to stop)
./scripts/install-launchd.sh             # then: always-on at login, auto-restart
./scripts/install-launchd.sh uninstall   # remove
launchctl kickstart -k gui/$(id -u)/local.workdiary   # restart after editing .env
tail -f ~/Library/Logs/workdiary.log
```

### Accounts (multi-user)
- **First run:** with no accounts, the app opens **Set up Work Diary**. The first account is the **super admin**. Every
  task, update, note and setting from before multi-user moves into it. For safety this page only works on the
  server itself (http://localhost:…); otherwise run `wd admin create`.
- **Others register** at **Create an account** on the sign-in page. The account is *pending*. Admins get a notification
  on their channels and a red badge on their name. **Your name › Users** → **Approve** / **Reject**. If the server can
  send email, the person is emailed when approved.
- **Private diaries:** everyone sees only their own tasks, updates, documents, milestones, notes, search, history and
  exports. Admins manage accounts; they cannot open another person's diary.
- **Users page (admins):** approve or reject, **Disable** (signs them out; the diary is kept), **Enable**,
  **Make admin** / **Remove admin**, and **Set password** for someone who forgot theirs. There's always at least one
  admin, and you can't disable or demote yourself.
- **Your name › Account:** change your name or password (this signs out your other devices) and sign out.
- **Forgot password:** the link on the sign-in page asks for the email. If the server can send email (SMTP or the
  email webhook in `.env`), the person gets a one-time link that works for 60 minutes. Choosing a new password signs
  them out everywhere. Admins are also told, so they can set a temporary password from **Users**, which is the way
  it works when email isn't set up. The page gives the same answer whether or not the email has an account, and
  allows 3 requests per 15 minutes. The link uses `WORKDIARY_URL`, so set that to the address people really use.
- **Settings** are per person: times, workdays, channels, **Email to** and **Teams webhook link**. macOS pop-ups are
  for admins only, because they appear on the machine running the app.
- **CLI:** works on the first admin's diary, or on `WD_USER=someone@company.com wd …`. Account commands:
  `wd admin create | users | approve EMAIL | reject EMAIL | disable EMAIL | make-admin EMAIL | password EMAIL`.
- **Security:** scrypt password hashes; sessions are random tokens in an HttpOnly, SameSite=Lax cookie, and only a
  hash is stored. Forms sent from other websites are refused. After 8 wrong passwords in 15 minutes, sign-in
  waits. Every query is limited to the signed-in user, and a query without a user fails instead of returning data.

### Running it on a server (later)
1. Copy the project and the `data/` folder (or start empty), then run `./scripts/setup.sh`.
2. In `.env`: `WORKDIARY_HOST=127.0.0.1`, `WORKDIARY_URL=https://diary.yourcompany.com` (links in messages, and the
   Secure cookie flag), plus the SMTP settings.
3. Put it behind HTTPS (nginx / Caddy / IIS) that forwards to `127.0.0.1:8765` and keeps the `Host` header
   (nginx: `proxy_set_header Host $host; proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`).
4. If the database has no accounts yet, create the admin **before** opening it up: `wd admin create`.
5. Run it as a service (`wd serve`, or systemd running `.venv/bin/wd serve`). The nightly backup holds everyone's
   data; copy `data/backups/` off the server.

### Configure
- **Channels and times:** use the web **Settings** page, which applies right away. From the CLI: `wd settings`, `wd settings set eod_time 18:30`.
- **Server secrets** (mail server, URL): edit `.env`, then restart. Each person's Teams link and email address are in their Settings.
- **Test:** use **Send test** in Settings, or `wd test-notify teams`.

### Quick-capture syntax (web box and `wd add`)
| Token | Meaning |
|---|---|
| `!high` `!low` (`!h` `!l`, or `p:high` in the terminal) | priority (default medium) |
| `#billing` | tag (any number) |
| `due:fri` `due:tomorrow` `due:+3` `due:2026-12-24` | due date |
| `on:tomorrow` `on:mon` | put it on a later day's plan |
| `@15:30` `@3pm` `@30m` `@2h` | remind me at that time / after that long |
| `!pin` | pin it: stays on Today's plan every day until done |
| `!wait` | waiting for a confirmation; work continues (add details from the ⏳ panel) |
| `!blocked` | blocked until confirmed |
| `every:day` `every:weekday` `every:mon,thu` `every:month:1` `every:month:last` | repeat it (see Repeating tasks) |

Before the **plan cutoff** (default 11:00), captures count as *planned*. After it they're tagged **⚡ came up today**.
On the web, both buttons are always there. In the CLI, use `wd plan …` or `wd add -u …` to choose explicitly.

> zsh tip: wrap text in **single quotes** when it contains `!` (`wd add 'Fix bug !high'`), or use `-p high`.

### CLI cheat-sheet
```
wd                      today (overdue · pending from earlier · plan · done)
wd plan 'Write Q1 report' -p high --due fri
wd add 'Vendor called about invoice #billing'      # came up
wd update 12 'Waiting on DBA review'           # progress update (last 3 shown under the task)
wd pin 12  /  wd unpin 12                      # stays on Today's plan (top) until done
wd remind 12 30m | 2h | 16:30 | tomorrow 10am | none
wd wait 12 --for 'Which IVR selection goes to the BOT' --on Ubona --until 'after UAT' -f +7   # work continues
wd wait 12 --for 'Prod window' --on Ops --block  # task blocked until confirmed
wd confirm 12 'Option 3 → BOT'                  # (-c N when a task waits on several things)
wd partial 12 'Options 1–2 confirmed' -r 'Option 3 routing' -f mon
wd unwait 12                                    # not needed any more
wd waiting                                      # everything awaited, grouped by who
wd start 12  /  wd done 12 13  /  wd drop 9  /  wd undo 12  /  wd hold 12
wd roll --all           pull all pending into today      wd roll 4 7
wd move 8 mon           reschedule
wd edit 8 --due +2 --remind 16:00 --tags billing,urgent
wd note 'Decided to postpone the migration'
wd ls yesterday · wd show 8 · wd search '#incident' · wd history · wd review [--month]
wd digest eod [--send]  preview or send a digest now
wd export -f md -o ~/Desktop/diary.md   ·   wd backup   ·   wd open
```

### How to use it daily
1. **~9:00, the morning digest arrives** (Teams/email/macOS). Open the web UI (`wd open`).
2. **Triage the carry-over.** For each item under *Overdue* / *Pending from earlier*, choose **→ Today**, or **⋯** to move it to another date or drop it. Or use **Move all to today**.
3. **Plan.** Type today's tasks in the capture box and press Enter after each. Add `!high`, `#tags` and `due:` as needed.
4. **During the day,** capture anything that comes up straight away. Use the box (press `/` to focus it) or `wd add '…'` from the terminal. Use **⋯ → Start working** when you begin something, and click the circle when it's done.
   On an ongoing task, click **＋ update** under it (or run `wd update 12 '…'`) to log progress. The last 3 updates show under the task (change the number in Settings). **Show 5 older updates** reveals the next 5 each time you click it, and **Hide older** folds them away again (set how many per click in Settings). The task page has them all.
   - **📌 Pin** long-running work. A pinned task sits at the top of Today's plan every day until it's done, and it is never "carried over".
   - **⏰** on every task sets a reminder in one click (30 min, 1 h, 2 h, 2 PM, 5 PM, tomorrow 10 AM, or a custom time). When one is set, the time shows next to it. Click it to change or clear it.
   - **⋯** has the rest: start/pause, waiting for a confirmation, move to tomorrow / next Monday / a date, edit, drop.
   - After any action, a message appears at the bottom-right. It goes away by itself, or close it with ×.
5. **Write diary notes** in the side panel (or with `wd note '…'`): decisions, blockers, who said what.
6. **~18:00, the EOD summary** lists what got done, what's still open (it carries forward automatically) and what came up.
7. **Fridays:** look at **Review** for the week. At month end, switch to **Month**. **Export → Markdown** gives you a shareable diary.

### Status and reminders on the task row
- **Status:** click the status label next to the title (To do / In progress / Done / Dropped) to change it.
- **Reminder with a note:** ⏰ **Remind**, type what you need to do then (e.g. "Send the UAT report to Radhe"), pick a time. The note is the headline of the notification, and shows under the task until it fires. CLI: `wd remind 2 4pm -n "Send UAT report"`.

### Milestones
Break a task into stages and tick them off: **More → Add milestones**, then type them in order, e.g.
`Bot development -> SIP trunking -> Testing -> Operation team testing -> UAT Signoff -> Go Live` (or one per line).
- The task row shows a progress bar, "2 of 6", the **next** milestone and its target date, plus a **Mark done** button for it. Click the bar to see the full checklist and tick/untick any stage.
- The task page's **Milestones** section edits everything: name, **target date**, **done date** (correct it if you tick something late), order (↑ ↓), delete, and **Copy milestones** from another task to reuse a flow.
- **Alerts:** each milestone with a target date warns you **2 days before** (change "Warn N days before" per milestone), then every day until it's done, including when it's late. Alerts arrive with the daily due alert and in the morning digest.
- **Reminders:** 🔔 *Remind me* on a milestone sends a one-off reminder at the date/time you pick, with an optional note.
- **Change the order:** drag the ⠿ handle, or use ↑ ↓, in the checklist under the task or on the task page. **Insert a step:** ＋ on any milestone adds a new one right after it, or pick **Where** (start / end / after a milestone) when adding several. The checklist closes when you click elsewhere or press Esc.
- Ticks are written to the task's timeline (task page). CLI: `wd ms 12 "A -> B -> C"`, `wd ms 12` (list), `wd ms-done 12` (next one), `wd ms-done 12 3 --on 2026-12-20`, `--undo`.

### Repeating tasks
For work that comes back, such as a weekly report or a monthly invoice run. Open the task, go to **↻ Repeat** and
choose *Every day*, *Every weekday*, *Weekly on…* (tick the days) or *Monthly on day…* (1–31 or the last day), with
an optional *Until* date. You can also type it while adding: `Weekly status report every:fri`.
- On each repeat day a new copy appears on that day's plan, marked **↻ Every Fri**.
- Each copy takes its title, notes, tags, priority and milestone names from the **latest** copy. To change the
  ones still to come, edit the latest copy.
- **No pile-up:** if the previous copy isn't done (or dropped) yet, it carries forward and no new copy is made.
- **Stop repeating** (on the task page or on ☰ → *Repeating tasks*) ends it. Copies already made stay.
- CLI: `wd repeat 12 mon,thu`, `wd repeat 12 month:last --until 2027-06-30`, `wd repeat 12 off`.

### Task templates
Save a task you do again and again, such as a new bot vendor with milestones *Bot dev → SIP → Testing → UAT →
Go-live*: **More › Save as template**, or **📋 Save as a template** on the task page. Saving with the same name
updates the template.
To use one, type the new title in the add box, then **📋 Templates** → pick one. You get a new task with the same
notes, tags, priority and milestones (all un-ticked). If the box is empty, the template's own title is used.
Manage them from ☰ → *Templates*. CLI: `wd template`, `wd template save 12 -n "Bot onboarding"`, `wd template use 2 -n "Onboard Gnani"`.

### Status update (weekly summary)
**Review** shows a ready-to-paste **📝 Status update** for the week (or month) you're looking at. It lists what
was done, milestones reached, work in progress (with milestone progress and the latest update), what you're
waiting on and from whom, and what's coming up next week. Edit it in the box if you like, then **Copy text** and
paste it into email or Teams. **Send to me** sends it to your own notification channels. Use ‹ › to pick another week.

### Week board
**Week** in the top bar shows Mon–Sun as columns. Open work sits on its planned day, and finished work sits on the
day it was done (✓). **Drag** a card to another day to re-plan it, or use its **⇄ Move** button (also on phones):
today, any later day this week, next Monday, or any date. Past days can't take new work. Left-over open work from
earlier weeks shows in an **Earlier** column. Milestone targets show as 🏁 under their day. **+ Add** at the bottom
of a day adds a task straight onto that day. ‹ › change week; the day name opens that day's page.

### Time tracking
- **⏱ Start** on a task starts a timer, and the task becomes *In progress*. Only one timer runs at a time: starting
  another stops the first. A ⏱ pill in the top bar shows what's running and for how long, and **■** stops it.
  Marking the task done or dropped stops it too.
- **Time you already spent** (a meeting, a call): on the task page, under **⏱ Time**, type `45m`, `1h30m` or `1.5h`,
  pick the day and add a note if you like. Every entry can be corrected (✎) or deleted there.
- The task row shows the total (⏱ 3h 20m). **Review** has **⏱ Time spent** per task for the week or month, and the
  status update adds the total and each task's time.
- Merging tasks keeps the time of both.
- CLI: `wd time start 12`, `wd time stop`, `wd time log 12 45m -n "call with Ops"`, `wd time show 12`, `wd time`.

### Pinned updates
Hover any update under a task and click **📌** to pin it: pinned updates always show at the top of the task (highlighted), however many newer updates come after them. Click 📌 again to unpin. The task page has **📌 Pin / Unpin** on every update. CLI: `wd show 12` lists update ids as `[uN]`, then `wd pin-update N` (or `--off`).

### Documents (attachments)
Attach files (PDF, images, Office files, mails… up to 25 MB each) to a **task** (⋯ → Attach a document, or the task page's **Documents** section), to an **update** (📎 next to the update box — text is optional), or to an **awaiting confirmation** (when adding it, or as proof when you click ✓ Confirmed / Partly). Rows show 📎 N; the task page lists every file with what it belongs to. CLI: `wd attach 12 ~/Downloads/signoff.pdf`, and `wd show 12` lists them.
You can also attach files while **creating** a task (📎 next to the quick-add box).
**See all of a task's documents in one place:** click **📎 N** on the task row for a list of every file (from the task, its updates and its confirmations, each labelled with where it came from), or open the task page's **Documents** section. The **Documents** page in the top menu lists every file across all tasks, grouped by task, with a search box and PDF / Images / Office / Mails / Text filters.
Files are stored in `data/attachments/` and copied to `data/backups/attachments/` by the nightly backup.

### Data & backups
- DB: `data/workdiary.db` (change the location with `WORKDIARY_DATA` in `.env`; a synced folder like iCloud Drive or OneDrive works).
- Nightly backup at 23:30 to `data/backups/` (the newest 30 are kept). Run `wd backup` any time.
- Restore: stop the service, copy a backup over `data/workdiary.db`, start it again.

### Tests
```bash
.venv/bin/pytest -q
```
