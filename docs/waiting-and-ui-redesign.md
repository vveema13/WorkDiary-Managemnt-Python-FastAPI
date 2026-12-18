# Waiting for confirmation + UI (v4)

v3 put the **whole task** into a `waiting` status and took it off Today. That was wrong: usually only **one part** of a task waits on someone while the work goes on. v4 fixes this.

## Model
- **`confirmations` table**: one row per thing a task waits for. A task can have several.
  `what · waiting_on · trigger_condition · follow_up_date · blocking (0/1) · status (open/confirmed/cancelled) · answer · created_at · resolved_at`
- **Not blocking (default):** the task keeps its status and its place on Today's plan. The open confirmation shows as a purple line under it and as a card in the side panel.
- **Blocking:** the task's status becomes `waiting` and it is shown as **Blocked until confirmed**. When the last blocking item is confirmed or cancelled, the task comes back to today's plan, in progress (`_sync_blocked`). It is never carried forward and `carry_count` doesn't change.
- `status='waiting'` can't be set by hand. Choosing another status for a blocked task unblocks it, and its confirmations stay tracked but no longer block.
- **Pinned** tasks sit at the top of **Today's plan** every day until they're done, whatever their plan date. They are never "pending from earlier" and never rolled.

## Migration (automatic, with `data/backups/premigration-*.db`)
1. v1 → v3: the existing table rebuild (adds the `waiting` status).
2. v3 → v4 (`_migrate_waiting_columns`): each `waiting` task becomes **an open, non-blocking confirmation**, and the task goes back to *in progress*. Old `confirmed_at` values become confirmed rows. The 7 old `waiting_*` columns are dropped (`ALTER TABLE DROP COLUMN`, SQLite ≥ 3.35; yours is 3.50).
Checked on a copy of the real DB: task #5 "UBONA TO OZ :: SIP trucnking" went back to in progress on Today, keeping its IVR question as an open confirmation (on KK Sir, after UAT Done, follow up Mon 21 Dec).

## API
| | Web | CLI |
|---|---|---|
| add | `POST /task/{id}/confirmations` (`blocking=1` optional) | `wd wait ID --for … --on … --until … -f … [--block]` |
| confirmed | `POST /confirmation/{cid}/resolve` (`answer`) | `wd confirm ID [answer] [-c CID]` |
| partly | `POST /confirmation/{cid}/partial` | `wd partial ID note -r remaining -f date` |
| edit | `POST /confirmation/{cid}` | — |
| not needed | `POST /confirmation/{cid}/cancel` | `wd unwait ID [-c CID]` |
| list | `GET /waiting` (grouped by person) | `wd waiting` |
Capture tokens: `!wait` (tracked, work continues) and `!blocked`.

## UI fixes in this round
| Issue | Fix |
|---|---|
| Notification had no ×; its space stayed until refresh | It's now a floating toast at the bottom-right (`position: fixed`, takes no space). × closes it, it auto-closes after 5 s (warnings stay), the element is removed, and `?msg=` is stripped from the URL so a refresh doesn't show it again. |
| Pinned tasks not in Today's list | Pinned tasks are part of Today's plan, at the top. |
| Waiting took ongoing tasks off Today | See Model. |
| Cluttered rows (5 buttons and a date picker on every row) | One row has: ✓ circle · title · HIGH · status pill · ⏰ 📌 ⋯. Everything else is in ⋯. Controls are faint until you hover the row. |
| Page jumped to the top after every click | Scroll position is restored after each action. Autofocus no longer scrolls the page. |
| Popovers off-screen in the side panel / on phones / near the bottom | `fit()` shifts them horizontally and flips them upward when needed. |
| Cryptic "0d" | "since today" / "1 day" / "N days". |
| Favicon 404 in the console | Inline favicon. |

## Testing
- `pytest`: 68 tests, including non-blocking vs blocking, several confirmations, unblocking by hand, both migrations, pinned tasks on Today, and the toast markup.
- Browser click-through (Playwright + Chrome) on a copy of the real data: **92/92 checks** at 1440 / 1100 / 820 / 390 px plus dark mode. It covers capture, the toast (×, no layout shift, no reappearing on refresh, auto-close), pin, reminder, ⋯ menu, adding a non-blocking and a blocking confirmation, confirming from the line and from the card, partly, edit with a follow-up date (red card, badge, "to chase"), add update, start, done, move, the task page, all pages returning 200, no horizontal overflow, every popover fully on screen, and no console errors.
