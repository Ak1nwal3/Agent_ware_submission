# Review: m5b-clients-and-owner-facts

Scope: uncommitted diff (contracts/db.py, contracts/llm_steps.py, core/act.py, core/owner_intent.py, core/prompts.py,
core/records.py, store/sqlite.py, tools/sheets.py, tests) against docs/plans/m5b-clients-and-owner-facts.md, AGENTS.md, spec §7.
Tests: `python -m pytest -q` -> 608 passed.

**BLOCKING: 0. NIT: 7.**

## Specific checks

- **(a) Can a Sheets failure or pause block or undo a booking, cancel or reschedule?** No. `sync_client_row` runs only
  after the calendar write and store write succeed, wraps everything in `try/except Exception`, and never raises.
  `ActionBlocked` (pause) and tool errors are audited by `ctx.call` (`tool_blocked` / `tool_error`). The booking,
  calendar event and confirmation stay as they are. Sheets calls go through `GuardedSheets` (pause_guard.py:89), so
  pause is checked on both `append_row` and `update_cell`.
- **(b) Can customer email text reach a Sheets cell as a formula?** No. All values go through `_cell` (sheets.py:27),
  which adds a leading `'` to `= + - @` after any leading whitespace or control characters, and writes use
  `valueInputOption="RAW"`. The header write in `_ensure_tab` also uses RAW with constant headers. Numbers are
  computed in code from the store. There is no delete or clear call. `batchUpdate` only ever sends a single `addSheet`.
- **(c) Can `upsert_thread` be given a fresh or blank Thread for an existing thread?** No. All six callers
  (records.py:141-145, approvals.py:115-118, pipeline.py:165-167, pipeline.py:206, proactive.py:342/354) use
  `get_thread(...) or Thread(...)`, so a new Thread is only built when no row exists. This diff does not touch
  threads. The one remaining exposure is a stale object (see N6). It is not a blank Thread, so it is not BLOCKING.
- **(d) Secrets or unmasked phone numbers in logs?** None. `NullSheets` logs only the tab name and column count. Audit
  rows store the sheet ref or "ok" as the result. The client email is in `OutboundAction.args`, as it already is for
  quotes. No phone numbers are written to the sheet or to logs.
- Owner price/hours: the model supplies only names and a weekday. Every price, total and opening time comes from
  `cfg.find_service` and `cfg.hours`. An unknown item gets "not on your price list" and is never priced. The total
  is shown only when 2 or more items were asked for and all of them matched. These answers are only reachable from
  the owner-gated `owner_intent` route, which keeps rule 9. They are read-only: no send, no config write.
- Ownership: each changed file is in the owning agent's folder as set in the plan. store/sqlite.py is runtime-builder's.
  The plan expected no store change, but the `upsert_client` merge is the round-trip fix the plan asked to verify.

## Findings

### N1 NIT: a placeholder sheet ref is saved forever (src/backoffice/core/act.py:162-164)
`NullSheets` returns `"null:clients:0"`, and `GoogleSheetsClient` can return `"Clients!?"`. Either value is saved to
`Client.sheets_row`. Once real Sheets is turned on, every later sync calls `update_cell` with a ref that fails the
regex at sheets.py:118. That gives a ValueError, 2 `tool_error` rows per column per event, and the client never gets
a row. This is likely during the demo if Sheets is switched on after the first test bookings.
Fix: only save a real ref:
`c.sheets_row = ref if isinstance(ref, str) and re.search(r"![A-Z]+\d+", ref) else ""` (and keep `upsert_client`).

### N2 NIT: reschedule syncs before the confirmation email (src/backoffice/core/records.py:341-342)
The sync runs before `_send_or_result`. This adds up to 12 Sheets calls between moving the calendar event and
sending the confirmation. If the send fails and `back()` rolls the event back, the row keeps the moved state (the
Updated and Last visit columns).
Fix: move `A.sync_client_row(ctx, b.client_id)` to just before `A._label(ctx, "backoffice/reschedule")` (success
path only). Cancel does no rollback, so its position at records.py:267-268 is fine. Moving it after the send there
too would still shorten the window.

### N3 NIT: the Name column is always blank (src/backoffice/core/act.py:158)
The only places that create clients are pipeline.py:60 and approvals.py:88, which call `Client(email=...)`. Nothing
ever sets `Client.name`, so column A is always empty, unlike plan acceptance 1 (`[name, email, ...]`).
Fix: in `act_booking`, before the sync, set the name when it is empty:
`c.name = c.name or clean_name(client_name)`. One way is to add an optional `name` argument to `sync_client_row`.
This is customer-supplied text, but it is data: it only reaches a cell through `_cell`.

### N4 NIT: store errors in the sync are swallowed without an audit row (src/backoffice/core/act.py:169-170)
`except Exception: pass` assumes `ctx.call` already audited the error. That is not true for `get_client`,
`list_bookings` or `upsert_client`. The worst case: the append succeeds, `upsert_client` fails, and the next event
appends a duplicate row with nothing logged (rule 10).
Fix: `except Exception as e: audit(t, ctx.item, "tool_error", "sync_client_row", type(e).__name__, "client row sync; booking stands", ctx.flags)`.

### N5 NIT: existing sheets keep the old Weekly headers (src/backoffice/tools/sheets.py:18)
`HEADERS["Weekly"]` changed from 2 columns to 6. `_ensure_tab` only adds missing tabs, so a spreadsheet that already
has a Weekly tab keeps the "Week, Report" header over 6-column rows.
Fix: none needed in code. Before the demo, use a fresh spreadsheet or fix row 1 by hand (note it in STATUS).

### N6 NIT (existing before this diff, outside its scope): a stale Thread write can undo a "no" (src/backoffice/core/proactive.py:340-342, src/backoffice/store/sqlite.py:150-156)
In the chaser, the `sent()` callback writes back the `thread` object it loaded before the send. If the pipeline
marks `client_said_no=True` / `stopped` on that thread during the send, the full-row overwrite resets it. That is
a narrow race between the scheduler thread and the poll.
Fix (runtime-builder, 2 lines in `upsert_thread`, safe because nothing ever lowers these fields, checked by grep):
`t.client_said_no = t.client_said_no or old.client_said_no; t.follow_ups_sent = max(t.follow_ups_sent, old.follow_ups_sent)`.

### N7 NIT: prices are rounded to whole units (src/backoffice/core/owner_intent.py:96,100)
`:,.0f` turns 12.50 into "13". This matches the rest of the codebase (scheduling.py, owner_text.py), and the demo
prices are whole numbers. If prices with decimals are ever allowed, switch every price format to `:,.2f` or `:,g`
in one pass.

Also noted, no action needed: the `upsert_client` merge (sqlite.py:166-169) means a caller can no longer clear
`phone` or `notes` by passing "". No caller does that today.
