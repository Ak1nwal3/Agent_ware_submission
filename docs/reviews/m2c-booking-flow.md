# Review: M2c booking flow (taken-slot offer, owner-approved pick, owner notice)

Plan: docs/plans/m2c-booking-flow.md (23 criteria). Scope: M2c changes in the uncommitted diff (core/, contracts/db.py Thread fields, tests).
pytest: `PYTHONPATH="src;." python -m pytest -q` -> **244 passed**.

Result: **1 BLOCKING, 6 NIT.**

## What holds (checked)
- (a) Pick matching (`pipeline._is_pick`, pipeline.py:140-155) compares only the extractor's `requested_start`, after `choose_slot` proved it free and in hours, with `Thread.offered_slots` written by our code from calendar data. The service must match `th.offered_service`, the recipient is always the header sender (act.py:72), and the price comes from `find_service`. Email text cannot add a slot, service, price or recipient. Test 9 covers the "you offered 10:00" claim.
- (b) Approve runs under `_LOCK` and re-checks the slot with strict `choose_slot` (approvals.py:273). If the slot was taken, it re-offers and never books another time. A stale offered slot in the past fails `s > now`.
- (c) Re-offer and decline each run `self_check`, go through `_send` (guarded mail: pause and rate limit), include the AI disclosure (`render_clarify_email` / `render_slot_declined_email`) and write audit rows. Approve while paused keeps the approval pending. Confirmation failure still rolls back.
- (d) `booking_notice` uses the config price, escapes the name and sender, and goes through `to_owner`, which audits and swallows errors, so there is no rollback. The Approve path passes `notify=False`, so there is no double notice. The queue is the channel's job (test 6).
- (e) The offer is stored only when the outcome is `clarified`, and every other outcome on the thread clears it. Day-only never matches (`_is_pick` and `decide` need_time).
- No secrets, no delete, no payment calls. Contract change limited to the two approved `Thread` fields.

## BLOCKING

1. BLOCKING - src/backoffice/core/pipeline.py:77-97 (owner: core-builder, `src/backoffice/core/`). When the pick matches, the offer is cleared (line 130) and the approval is left pending. If the customer then sends another message in the same thread ("Mon 11:30 please, just checking", or a different time), it no longer counts as a pick. The pipeline books it alone and emails a confirmation. When the owner then sends `<id> 1`, the slot is our own event, so `_reoffer` emails the customer "Sorry, Mon 30 Nov at 11:30 is already taken" with new times, right after confirming that exact slot. If the second message asked for a different time, Approve books a second appointment for the same customer. Reproduced with the test fakes: second mail -> `acted`, 1 event; owner Approve -> "time was taken", and the customer got 3 emails (offer, confirmation, contradictory re-offer). This also lets a repeated message skip the owner step the pick was meant to require.
   Fix (smallest): in the `confirm_booking` branch, before `choose_slot`, load the thread. If `th.status == "waiting_owner"` (a pick or other approval is still pending), set `Decision(action="ask_owner", proposed="confirm_booking", reason="earlier request still waiting for the owner", needs_owner_because=...)` and send no customer email. Add one test: pick, repeat mail, Approve -> exactly 1 event, 2 customer emails, no "already taken" email. (Optional extra: in `approvals._execute`, if `store.bookings_between(slot)` already holds a booking for this client at this slot, close the approval as already booked instead of re-offering.)

## NIT

1. NIT - src/backoffice/core/pipeline.py:196 - the NIT 4 fix does not work. The redaction marker is uppercase `[REDACTED]` (safety.py:86-92), but the regex `\[[a-z]*$` only matches lowercase, so a cut `... [REDACTED` fragment is left in. Verified: `'x'*590 + ' sk-ABCDEFGHIJKLMNOP'` -> `'... [REDACTED'` after the cut. No secret leaks. Fix: `re.sub(r"\[[A-Za-z]*$", "", ...)`.
2. NIT - tests/test_m2c_booking_flow.py:348-356 (owner: tester) - test 22 passes without testing anything. `"a"*595 + "sk-..." + "b"*4400` has no word boundary before `sk-`, so the long-token pattern redacts the whole 5000-char run to a single `[REDACTED]`, and the 600-char cut never touches a marker. The assert also checks lowercase `"[re"`. Fix: use `"a "*297 + " sk-abcdefgh12345678 " + ...` so the marker starts near char 595, and assert `"[RED" not in prompt` (or match `\[[A-Z]*$` per row).
3. NIT - src/backoffice/core/pipeline.py:78-81 - the plan allows a pick with an empty extracted service ("the 11:30 one"), but `decide` asks "Which service would you like to book?" first, because `svc` is None. The demo still works because the prompt tells the extractor to take facts from the history. Fix (optional): when `ext.service` is empty and the thread has `offered_service`, fill `ext.service` from the thread before `decide`. The value is ours, not the email's.
4. NIT - src/backoffice/core/owner_commands.py:80-89 / approvals.py:322 - if `decide_approval` raises inside `reject_approval`, the result is `failed`, but the owner still gets "#id rejected ... I could not email them (error: ...)" while the approval stays pending. Fix: let `reject_approval` return a distinct detail for "not recorded" (or decide in owner_commands first) and send `not_done` in that case.
5. NIT - src/backoffice/core/approvals.py:294-316 / owner_commands.py:100-102 - when `_reoffer` finds no free slots (`offer == []`), the customer gets "Which other day or time suits you?", but the owner is told "I offered them new times." Fix: pass `bool(offer)` to `OT.reoffered` and say "I asked them for another time" when it is empty.
6. NIT - src/backoffice/core/scheduling.py:38-44 - `is_day_only` treats UTC 00:00 as day-only for any business timezone. That is fine for Lagos (01:00, closed), but in a UTC-5 business a real 19:00 request would be read as day-only. Fix (optional): apply the UTC rule only when `local(...).hour` is outside every opening range, or note this limit in the shortcut comment.

## M2b NITs status
- NIT 1 (escape sender in alerts): fixed through `Ctx.who` at every alert site in act.py and pipeline.py:30. Test 19 covers it.
- NIT 2 (`fmt_when` day-only): fixed, owner_text.py:34-35. Test 20 covers it.
- NIT 3 (`is_day_only` for 00:00Z): fixed, used in decide.py, choose_slot, render_time_question and fmt_when. Test 21 covers it.
- NIT 4 (partial `[redacted`): NOT fixed (NIT 1 above), and its test is vacuous (NIT 2 above).

## Not checked
- Live Gmail threading (whether a real reply carries the same `thread_id`), the real OpenAI extractor reading picks from the history, and the Twilio queue beyond the fake.

---

# Round 2

pytest: `PYTHONPATH="src;." python -m pytest -q` -> **250 passed**. Result: **0 BLOCKING, 2 NIT.**

## B1: closed
- `pipeline._pending_for_thread` (pipeline.py:157-167) runs after `decide` and before any act branch. Any `confirm_booking` or `clarify` decision in a thread that has a pending action approval becomes `ask_owner`. The customer gets no email and no event is created. A store error returns `0`, so it fails to the owner. Triage is excluded.
- Round-1 repro (pick, same-time follow-up, Approve): 1 event, 2 customer emails, no "already taken". A different-time follow-up gives the same result. Test `test_b1_followup_while_pick_pending_goes_to_owner` covers both.
- Follow-up in the same thread from a different sender (eve@): `asked_owner`, 0 events, no email to eve. Safe.
- Owner rejects, then the customer sends a free time: the normal path books it alone (the pick cleared the offer, so the time is a plain request). This is the M1 rule, OK. Covered by `test_b1_after_decision_new_booking_takes_normal_path` (approve variant).
- Abuse/suppression: the hold lasts only while a pending approval exists for that thread. The owner clears it with 1 or 3. This matches rule 5 ("if the owner doesn't answer, the item waits"). Email text cannot create an approval for another thread, because `thread_id` comes from Gmail metadata. No new path acts without the 4 steps, and no new send skips `_send`.
- NIT 1 fixed (verified: a cut `[REDA` is stripped). NIT 2 test now places the marker at the cut and asserts `[RED`. NIT 3/4/5 fixed with tests. No tests were weakened.

## NIT
1. NIT - src/backoffice/core/approvals.py:65-67 (core-builder). Each follow-up makes a second approval (#2) with `proposed=confirm_booking` and the same slot. If the owner approves #1 and then #2, `choose_slot` sees our own event and `_reoffer` emails the customer "Sorry, Mon 30 Nov at 11:30 is already taken" right after the confirmation. Reproduced: 1 event, 3 customer mails (offer, confirm, contradictory re-offer). This now needs an owner action, and the owner was told "follow-up in a thread already waiting on your approval #1", so it is not blocking. Fix: in `_execute`, before `_reoffer`, check whether `store.bookings_between(slot)` (or a calendar event) already holds this sender at this start. If so, return `acted` with "Already booked, nothing sent." Optional extra: when a pending approval is decided, close the other pending action approvals for the same thread.
2. NIT - src/backoffice/core/pipeline.py:70-74 (core-builder). A `clarify` follow-up (for example day-only "or maybe Tuesday?") is rewritten with `proposed="confirm_booking"`. Owner Approve then books the first free slot (Tue 09:00), a time the customer never picked. The owner message says no time was given (test 20), so the owner is warned. Fix: keep `proposed=decision.proposed` (`"clarify"`) for clarify follow-ups. Approve then closes it as "Marked handled" and the owner uses Edit to reply.

## Not checked
- Live Gmail thread ids, the real extractor, and owner behaviour with several pending approvals on the monitor page.

---

# Reply threading fix (src/backoffice/tools/gmail.py `_mime`, lines 81-97)

pytest: `PYTHONPATH="src;." python -m pytest -q` -> **255 passed**. Result: **0 BLOCKING, 2 NIT.**

## Checked
- Header injection: `" ".join(v.split())` collapses CR, LF, tab, VT, FF, \x1c-\x1f, \x85, U+2028 for Subject, Message-ID and References. Other control chars (NUL, ESC) are not stripped, but `EmailMessage` RFC 2047-encodes them (`=?utf-8?q?a=00b=1B...?=`), so they cannot end the header. Very long subjects (2000+ chars) fold to 78-column lines. A "Bcc: evil@x" subject stays inside Subject (test_m2c_reply_threading.py:55-56). No injection.
- Recipient: `To` is still the `to` arg. Only Subject, In-Reply-To and References come from the thread. Gmail does not route on these headers. The body is unchanged, so `check_send` (pause, rate limit, AI disclosure on body) and self-check still run on the same text as before.
- Canary or secret-like text in the subject: it is customer-supplied and goes back only to the same `to` in the same thread. It cannot leak our data, so self-check does not need to see the subject. It is used only as a header and never reaches an LLM prompt or a decision. Rule 3 holds.
- Read-only: `threads().get(format="metadata")` reads only. Nothing deletes or modifies.
- Failure: if the metadata get raises, `_mime` raises before `messages().send`, so nothing goes out. `ctx.retry` (act.py:45-52) builds the MIME again and sends at most once. A second failure goes to the existing log-and-alert path. No double send and no half-send are added. `record_email_sent` runs only after a successful send.

## NIT
1. NIT - src/backoffice/tools/gmail.py:90-92 (integrations-builder). The sent Subject can differ from the `subject` arg, and the audit row (act.py `ctx.call` args) logs the arg, not the actual header. Fix (optional): return or log the final subject, or accept the mismatch, since the thread id is in the row.
2. NIT - src/backoffice/tools/gmail.py:95 (integrations-builder). The References chain from untrusted mail is unbounded. A very long chain only makes a big folded header, so it is harmless. Fix (optional): keep the last ~10 ids: `" ".join((h("references") + " " + mid).split()[-10:])`.
