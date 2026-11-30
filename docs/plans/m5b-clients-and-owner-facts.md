# M5b: Clients tab + owner price/hours questions

Spec/rules: AGENTS.md 2 (prices only from config), 10, 11, 12. Builds on m5-records.md (Sheets) and m2d-owner-tasks.md (business_question).

## Contract changes (already made by architect)
- `contracts/db.py` `Client.sheets_row: str = ""` (rows are JSON blobs, no migration).
- `contracts/llm_steps.py` `BusinessQuery` += `"prices"`, `"hours"`; `OwnerIntent` += `items: list[str] = []`, `day: Literal[mon..sun] | None = None`.
- `contracts/tools.py` unchanged: `SheetsClient.append_row` already lists the `"clients"` tab.

## 1. Clients tab
Decision: ONE row per client, ref stored in `Client.sheets_row`. First sync = `append_row("clients", row)`, save ref on the client. Later syncs = `update_cell` on columns C..F (Bookings, Last visit, Services, Updated). Name/Email are written once (A, B) and also rewritten if the client has a name now (A only when changed is not needed: just update A and B too, 6 cells, still simple).
- Columns: Name, Email, Bookings (count of non-cancelled bookings), Last visit (latest non-cancelled booking start <= now, local date, else ""), Services (distinct, comma separated), Updated (clock now).
- All values computed in code from the store's bookings; nothing from email text beyond the stored name/email (formula guard in `_cell` already covers `=`, `+`, `-`, `@`).
- Hook points (call `sync_client_row(ctx_or_tools, client_id)` after the store write): `core/act.py` act_booking after `add_booking`; `core/records.py` cancel (~line 252) and reschedule (~line 320) after `_upd`. Also the owner-approved booking path if it does not go through act_booking (builder: grep `add_booking`).
- Failure/pause: wrap in try/except. `ActionBlocked`(paused) or any error -> audit row `tool_error`/`blocked` (rule 10), NO owner alert spam (at most reuse `_sheet`-style one alert is not needed), never raise, never roll back the booking. Do not retry more than the existing `ctx.retry` (once).
- Backfill: minimum = none on startup. Existing clients appear when their next booking event happens. Skipping bulk backfill avoids a write storm and a second code path. (If wanted later: one owner command looping `sync_client_row`.)
- Missing tab on an existing sheet: in `GoogleSheetsClient`, add `"Clients"` to `TABS` (`"clients": "Clients"`) and `HEADERS`. Add `_ensure_tab(title)` called once per title per process from `append_row`/`update_cell`: `spreadsheets().get(fields=sheets.properties.title)`; if title missing, `batchUpdate` with a single `addSheet` request, then write the header row via `values.update` RAW. addSheet is additive only (no delete; module docstring says "no batchUpdate", reword it to "no delete/clear"). New sheets created by `_create` get Clients automatically via HEADERS.

## 2. Owner price/hours questions
- `core/prompts.py` owner-intent prompt (line ~76): add `prices` (items = service names asked, empty for the whole list) and `hours` (day = weekday asked, empty for all). Model picks query and names only.
- `core/owner_intent.py` `_business_question`, two new branches using live `tools.config`:
  - prices: for each item `cfg.find_service(item)`; line `name - {currency} {price}`; unmatched -> `"<esc(item)>: not on your price list"`. Empty items -> list all services. Sum line only if 2+ items all matched ("Total"), computed in code.
  - hours: day given -> that day's ranges as `HH:MM-HH:MM` or "closed"; none -> all 7 days. Weekday names for display come from code.
  - Format through `OT.query_answer`; item text through `OT.esc`. Audit as existing (`owner_business_question`, query name).
- This stops owner text like "How much for braids and a manicure" reaching `owner_help` "no handler matched". Read-only; no sends, no config change.

## Files and builders
| File | Builder |
| --- | --- |
| `src/backoffice/tools/sheets.py` (TABS, HEADERS, `_ensure_tab`, docstring) | integrations-builder |
| `src/backoffice/core/records.py` (`sync_client_row`, cancel/reschedule hooks), `core/act.py`, `core/owner_intent.py`, `core/prompts.py`, `core/owner_text.py` (if a formatter is needed) | core-builder |
| tests | tester |
runtime-builder: not needed (store handles the new field as JSON; verify `upsert_client` round-trips `sheets_row`). Integrations can go first/in parallel; core calls `sheets.append_row("clients", ...)` through the existing interface.

## Acceptance criteria
1. First confirmed booking for a new client calls `append_row("clients", [name, email, 1, "", "Braids", now])` once and stores the returned ref in `Client.sheets_row`.
2. A second booking for the same client calls `update_cell` (not `append_row`) with Bookings=2 and the services list de-duplicated.
3. Cancelling a booking lowers Bookings and recomputes Last visit/Services; reschedule updates Updated; no new row appended.
4. Sheets raising an exception, or paused (`ActionBlocked`), leaves the booking, confirmation email and calendar event intact and writes an audit row; no exception escapes.
5. A client name like `=HYPERLINK(...)` is written with the leading `'` (formula guard); no delete/clear call exists.
6. `GoogleSheetsClient` on an existing sheet lacking "Clients" issues exactly one `addSheet` + header write, then appends; with the tab present it issues none; `_create` includes Clients with the six headers.
7. Owner "How much for braids and a manicure" (intent `business_question`, query `prices`, items `[braids, manicure]`) replies with both prices from config and a code-computed total; no model-supplied number appears.
8. Unknown item ("how much for massage") replies "not on your price list" for it; an alias resolves via `find_service`.
9. Owner "What time do we open on Saturday" (query `hours`, day `sat`) replies with config hours, or "closed" when the day is missing; no day -> all seven days.
10. Messages from a non-owner number asking prices/hours are still ignored and logged (rule 9); an invalid/unknown query still falls to the existing handling (returns False, no crash).
