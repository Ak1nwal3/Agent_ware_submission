# Review: M5 records (quotes, invoices/receipts, reschedule/cancel, questions, spam, real Sheets)

Plan: docs/plans/m5-records.md (criteria 1-29, contracts C1-C5). Rules: AGENTS.md 1-15; spec §4, §7.
Test run: `python -m pytest -q` **571 passed** (7 s), fakes only. Probes in the session scratchpad (`probe_m5.py`); nothing added to the repo.
The plan said "586+" existing tests, but no test was deleted (the only test edits are the 2 intended ones), so that number in the plan is just wrong.

Result: **1 BLOCKING, 8 NIT.**

What is solid:
- Money (rules 2 and 4): quote lines and the total come only from `cfg.find_service` (`records.py:113-120`, `scheduling.py:502-510`). A client-claimed `quoted_price`, discount wording (classifier flag or `_DISCOUNT` on the raw subject/body), unknown items and quantities outside 1-20 all go to the owner (`decide.py:239-270`). `payment_detail_change` and `amount_mismatch` are in `FORCE_OWNER_FLAGS`. The amount, finite, subtotal+tax, currency and vendor checks are done in code. The `PAY_RX` backstop runs before `decide` (`pipeline.py:371`). Invoices never reply and never pay, and no payment tool exists.
- Attachments (rule 3): JSON-quoted in its own `ATTACHMENTS (quoted, untrusted)` block (`prompts.py:485`). Text goes through `inspect_untrusted` and `redact_secrets`. Caps are 3 files, 1 MB, 6000 chars and 5 PDF pages. A pypdf failure gives "unreadable pdf", and there is a cp1252 fallback. An injection inside an attachment raises `injection_attempt`, which gate() forces to the owner.
- Reschedule/cancel identity: the candidates are only the header sender's own bookings (`records.py:201-224`, sender = `parseaddr(From)`, Reply-To ignored). The service comes from the booking. `execute_reschedule` re-checks that the booking owner matches the approval sender, re-checks the slot, and skips a replayed move. A send failure after a move rolls the move back, or alerts if the rollback fails.
- Sheets: RAW input, a `'` guard, a 300-char cap, no delete/clear. The create step runs inside the guarded append, so pause blocks it. The scope split is correct (Docs and Sheets each request only BASE + their own scope). Startup gates on the saved scopes, so it never prompts for consent. The owner gets the URL once. A Sheets failure after a send alerts the owner and never rolls back the email.
- Regressions: the quote thread stays `done`, so only the quote chaser fires. Stop-on-no and the pending-approval routing are extended to the new kinds. Triage is unchanged. The official traps run inside the suite.

## BLOCKING

### B1. Cancel: pause between the calendar delete and the confirmation leaves a silent half state
- File: `src/backoffice/core/records.py:254-255` (with `_send_or_result` `:76-77`). Owner: core-builder.
- Problem: `_send_or_result` returns `outcome="paused"` without alerting anyone. `_cancel` then returns `outcome="failed"` ("cancelled; paused"). At that point the calendar event is deleted and the booking row is `cancelled`, but the customer gets no confirmation and the owner gets no alert. Because the final outcome is not `paused`, `poll._seen` never retries it. Even if it did retry, the booking is already gone and the retry would land on "no upcoming booking". I confirmed this with a probe: pause set inside `gmail.send` gives outcome `failed`, status `cancelled`, **0 owner alerts**. This breaks rule 11 (never half-send, alert on failure). The same path is reached by the `rate_limited`/blocked branch only through `ctx.alert`, so that branch is fine.
- Fix: in `_cancel`, when `r is not None`, always alert the owner. For example: `if r.outcome == "paused": ctx.alert(f"The booking of {ctx.who} ({b.service}) was cancelled, but the confirmation email was held by Pause. Please tell them after Resume.", "Cancel not confirmed")`. Keep the return value `failed`. Add a test: pause is set inside `send` during a cancel, and the test expects exactly 1 owner alert.

## NIT

1. `pipeline.py:406-421` (core-builder): in a reschedule-offer thread (`th0.offered_booking_id` set), if the customer replies with a free time that we did not offer and the classifier says `booking`, the booking branch creates a **second** booking and leaves the original in place. A probe confirmed this: there are 2 `confirmed` bookings, and the owner only gets a normal booking notice. Plan C4 meant replies in that thread to be read as reschedules. Fix: in the booking branch, when `th0 and th0.offered_booking_id` and the reply is not a pick, re-route to `R.handle(ctx, cls, ext, decision.model_copy(update={"proposed": "reschedule"}))`. The simpler alternative is `ask_owner`.
2. `records.py:183-197` / `scheduling.py:531-554` (core-builder): if every topic it asks about is empty in the config (for example `address` with `contact.address == ""`), the email is sent with only a greeting and the signature (probe P3). Fix: if `parts` is empty, return `Out(_ask(d, "question topic not covered by the config"))`.
3. `decide.py:278-280` (core-builder): the duplicate check compares the stored `Document.vendor` (which went through `OT.esc`: whitespace collapsed, `*_~\`` stripped, truncated) with the raw `ext.vendor`. A vendor such as "ACME  Ltd" or "my_vendor" is therefore never detected as a duplicate. Fix: compare `OT.esc(ext.vendor, 100).lower()` on both sides.
4. `records.py:249-253` and `:315-322` (core-builder): `update_booking` (on cancel and on move/rollback) has no audit row. `act_booking` does audit `store.add_booking`. Fix: audit `tool_call`/`tool_error` `store.update_booking` (rule 10).
5. `records.py:165-176` (core-builder): the Sheets row is written before `add_document`. If the store write fails, the sheet keeps a row that has no `source_id` guard, so a later resend of the same invoice adds a second sheet row. Fix: call `add_document` first, then `_sheet`, then `update` `sheets_row` (the same order `_quote` uses).
6. `tools/sheets.py:24-28` (integrations-builder): the formula guard checks only `= + - @`. A leading tab or CR followed by `=` (the OWASP CSV list) is not prefixed. RAW already stops evaluation inside Sheets, so the risk is only on CSV export into Excel. Fix: also prefix when `s[:1] in ("\t", "\r")`, or apply the guard to `s.lstrip()`.
7. `attachments.py:408-412` + `classify.py:193-195` (core-builder): image attachments on **any** email type (a booking with a photo, spam) are sent to the extraction call. The comment says this happens "only when a receipt photo is attached". This costs extra tokens and gives more surface for image-borne text, although the output is still schema data only. Fix: correct the comment, or drop images unless the classification is `invoice`/`receipt` (that needs a second extraction call, so simply documenting it is fine).
8. `tools/sheets.py:54-69` (integrations-builder): the first-use create is not serialised. A scheduler tick and the webhook thread appending at the same moment with no `sheets_id` could each create a spreadsheet. Fix: hold a module `threading.Lock` around `_sheet_id`. Low likelihood with one poller.

## Contract deltas

C1-C5 are applied as approved (`llm_steps` flags/fields, `gates.FORCE_OWNER_FLAGS`, `db.Document.source_id`, `Quote.sheets_row`, `Thread.offered_booking_id`, `Store.list_bookings`). Old rows load with defaults (tested). No other contract changes.

Updated tests: `test_m1_pipeline.py:142` (a quote with no items now gets a clarifying question, per criterion 10) and `test_m2d_units.py:262` (the scope split). Both are justified by the plan and neither weakens a safety assertion.

---

# Round 2

Test run: `python -m pytest -q` **589 passed** (7 s). The test edits are the same 2 as in round 1 (`test_m1_pipeline.py:142`, `test_m2d_units.py:262`) plus `tests/fakes.py`. No safety assertion was weakened.

Result: **0 BLOCKING, 3 NIT.** Ready to commit.

## Round 1 findings
- **B1 closed.** `records.py:267-271`: if the cancel confirmation is held by Pause, the owner now gets the alert "Cancel not confirmed" and the outcome is `failed`. Other send failures were already alerted in `_send_or_result`. Because the outcome is `failed`, poll never retries, so the calendar delete is never redone.
  - Paused reschedule (`records.py:340-358`). The rollback `move_event` is blocked by `pause_guard`, so `back()` fails twice and `rolled` is False. The calendar event and the booking row both stay at the new slot (the row was updated before the send), so they agree with each other. The owner gets the "could not be moved back" alert. The outcome is `failed`, so there is no poll retry and no double move. If the rollback does succeed, the row is restored and the result is `paused`. The retry after Resume then starts again from the restored state and moves the event once. There is one rare edge case: the rollback succeeds but `store_row(*old)` fails, which leaves the row on the new slot and the calendar on the old one. A retry then moves the event to the requested slot, so the state converges and nothing is duplicated. Acceptable.
- **NIT1 closed.** `pipeline.py:85-87`: an `act/confirm_booking` reply in an `offered_booking_id` thread is re-routed to `reschedule`. This happens after the pending-approval check and outside triage. It goes through `R.handle` → `_reschedule`, which runs the owner-only lookup, the slot re-check, the self-check and the move with rollback. So a second booking can no longer be created.
- NIT2 (empty answer → owner), NIT3 (vendor normalisation), NIT4 (`_upd` audit rows), NIT6 (sheets lead chars), NIT7 (images only for invoice/receipt) and NIT8 (create lock) are done.
- NIT5 (the DB row is written before Sheets) is not done. It is acceptable for now. The worst case is a duplicate sheet row after a store failure plus a resend of the same invoice. That costs no money, sends no customer mail, and leaves a store error in the audit log. Upgrade later with `Store.update_document` (contract, architect).

## NIT
1. `src/backoffice/tools/sheets.py:32` (integrations-builder): `s[:1] in "\t\r\n"` is True for `""`, so every empty cell is written as a literal `'` (probe: `_cell('') == "'"`). Fix: `... or (s[:1] != "" and s[:1] in "\t\r\n")`, or use `s[:1] in ("\t", "\r", "\n")`. Add one assert for `_cell('') == ''`.
2. `src/backoffice/core/records.py:355-357` (core-builder): when the rollback was blocked by Pause, the owner alert says "Confirmation ... was not sent and the event could not be moved back" but does not say why. Fix: add "(Pause is on)" when `r.outcome == "paused"`. Cosmetic.
3. `src/backoffice/core/pipeline.py:85-87` (core-builder): the re-routed reschedule skips the reschedule-only `invalid_date` check in `decide._records`. The booking-side date checks and `choose_slot` still refuse past slots, so nothing unsafe gets through. Fix (optional): run the `invalid_date` test on re-route as well, or leave it as is.
