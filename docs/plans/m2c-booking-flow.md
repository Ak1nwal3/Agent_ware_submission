# M2c: booking flow (taken slot offer, owner-approved pick, owner notice)

Spec: §2, §4, §7. AGENTS.md rules 2, 3, 5, 6, 7, 8, 9, 10, 11, 12 apply. Builds on m2-owner-loop and m2b-live-fixes.
gate(), self-check, pause, 24h queue, rate limit, max 2 follow-ups are untouched. Nothing here refunds or spends.

## Contract changes (Approved by owner; applied in contracts/db.py)

One file, `src/backoffice/contracts/db.py`, model `Thread` gets two fields with defaults:

```python
offered_slots: list[datetime] = []   # slots WE offered in the last "taken" reply (aware datetimes)
offered_service: str = ""            # config service name the offer was for
```

- Why Thread: it is already keyed by Gmail thread id, already read and upserted by the pipeline, and rows are JSON blobs
  (`SqliteStore._insert` dumps `model_dump_json`), so no table change and old rows load via the defaults.
- No `Store` Protocol change, no `MailClient`/`CalendarClient`/`OwnerChannel` change, no config change, no LLM-step change.
- Approval payload is a free dict: new keys `picked_slot: bool` (stored by us, see below). No model change.

## Behaviour

### A. Requested time inside hours but taken: offer, never auto-pick
- `scheduling.choose_slot` change: if `requested_start` has an explicit time (not day-only, see NIT 3 helper) it returns that slot
  only if `s > now`, in hours and `calendar.is_free`; otherwise `None`. It no longer falls through to `find_free_slots` for an
  explicit time. Day-only or no start keeps today's fallback (first free slot; this is only reached through an owner Approve).
- New `scheduling.render_offer_question(cfg, calendar, svc, s, now) -> tuple[str, list[datetime]]`, fixed text, no LLM, no price:
  slots = `calendar.find_free_slots(max(s, now), dur, 3)`, localised, kept if `> now`, `!= s`, `in_hours`; max 3.
  - slots found: `Sorry, {Mon 30 Nov} at {10:00} is already taken. The next free times for your {service} are {Mon 30 Nov at 11:30}, {Tue 01 Dec at 09:00} or {Tue 01 Dec at 10:30}. Please reply with the one you would like.` (1 slot: `The next free time ... is {..}`; 2 slots: `{a} or {b}`)
  - none, or calendar error: `Sorry, that time is already taken. Which other day or time suits you?` and an empty slot list.
- `pipeline._run`: in the `confirm_booking` branch, `slot is None` and the start was explicit -> `Decision(action="clarify", ...,
  clarifying_question=q)` using the question above and remember `offer = slots`. (`slot is None` with day-only/no start keeps the old
  "no free slot that day" text.) The clarify email goes through `self_check` and `act_clarify` as today.
- Persisting the offer: in the existing thread-upsert block at the end of `_run`, if `result.outcome == "clarified"` and `offer` then
  `th.offered_slots = offer; th.offered_service = svc.name`; in every other outcome set both to empty (offer consumed or superseded).
  A paused or failed send stores nothing. Slots in the past are ignored when matching.

### B. Customer picks an offered slot: owner approves, then book
- Safe recognition (rule 3): the offer lives in OUR `Thread` row, written by our code from calendar data. The email only supplies the
  extractor's `requested_start`. In `_run`, after `choose_slot` returned a free `slot` and `decision.action == "act"`:
  `th = store.get_thread(item.thread_id)`; match iff `th.offered_slots` non-empty, the extracted service is empty or equals
  `th.offered_service` (case-insensitive via `find_service`), no FORCE_OWNER flag (already guaranteed: such items never reach `act`),
  and `local(slot[0])` equals one of `th.offered_slots` to the minute. Nothing else is trusted; the email never names a slot we store.
- Match -> `Decision(action="ask_owner", proposed="confirm_booking", reason="customer picked an offered slot",
  needs_owner_because="customer picked an offered slot")`, no email to the customer yet, no calendar write. `act_ask_owner` gets
  `picked=True`: the stored payload adds `"picked_slot": True`, `requested_start` = the slot, and `requested_end` = None.
- No match -> treated as a normal new request (books alone if free, offers again if taken, clarifies otherwise).
- Slot taken at pick time (`choose_slot` -> None) -> normal path A: new offer to the customer, owner not asked.
- Owner text: `owner_text.approval_request(..., picked=False)`. When `picked`: title `\U0001F514 *Approval #{id}* - slot picked`,
  `Why you:` = `They picked one of the times I offered. Approve to book it.`, the usual From / Wants (config price) / When lines and the
  `{id} 1 / 2 / 3` options (option 1 = `Approve - book it and email them`).
- Approve (`approvals._execute`, `confirm_booking`): unchanged checks, then `choose_slot` (strict for explicit times, see A).
  - slot free -> `self_check` (slot_free, price from list) -> `A.act_booking(..., notify=False)` -> customer confirmation email with the
    AI disclosure -> owner gets the existing `approved` confirmation (`Booked {svc} on {Mon 30 Nov 10:00} and emailed them.`). Unchanged.
  - slot taken since the pick (explicit time and `choose_slot` -> None) -> do NOT book: build the offer like A, self-check and send it to
    the customer via `A.act_clarify`, save the new offer on the thread, return `ActResult(outcome="clarified",
    detail="That time was taken, so I offered them new times.")`. `owner_commands` treats `clarified` as closed: `decide_approval(aid,
    "approved", now)` and sends `OT.reoffered(aid, sender)` = `ℹ️ *#{id} time was taken*\nI offered {sender} new times. Their pick will come to you again.`
  - paused or send failure -> outcome `paused`/`failed`, approval stays pending (existing `not_done` template).
- Edit works as today (owner text goes to the sender via `render_owner_reply_email`, thread offer cleared at pick time already).
- Reject of an approval with `payload.picked_slot`: new `approvals.reject_approval(ap, tools) -> ActResult`. It records the rejection
  first, then sends a fixed email (self-check + `check_send`, AI disclosure): `scheduling.render_slot_declined_email(cfg, name, when)`:
  `Hi {name},\n\nThank you for choosing a time. Unfortunately we cannot confirm {Mon 30 Nov at 11:30} for you. Please reply with another day or time that suits you and we will check it.` + signature + disclosure. Sensible, no price, no promise,
  no new slot list (avoids a loop). Rejecting any other approval still sends nothing. `OT.rejected(i, note)`: note `""` keeps
  `Nothing was sent to the customer.`; reply sent -> `They were told that time is not available and asked for another time.`;
  reply failed/paused -> `I could not email them ({why}). Please reply to them yourself.`

### C. Owner notice on every auto-booking
- `act.act_booking(..., notify: bool = True)`. After the booking is recorded (end of the success path), when `notify`:
  `ctx.to_owner(OT.booking_notice(cfg, svc, sender, slot, client_name))`. `to_owner` already swallows exceptions and audits the
  tool error, so a failed notice never undoes the booking (rule 11: booking was already confirmed; log + audit, no rollback).
  `approvals._execute` passes `notify=False` (the owner just approved and gets the `approved` message).
- `owner_text.booking_notice(cfg, svc, sender, slot, client_name)`:
  ```
  \U0001F4C5 *New booking*

  *Who:* {esc(client_name or sender)} ({esc(sender,80)})
  *Service:* {Cornrows (90 min) - NGN 8,000}   <- cfg.find_service only, never the email's price
  *When:* {Mon 30 Nov, 10:00}

  Confirmation emailed. Nothing needed from you.
  ```
- Outside the 24h window the existing channel queues it (rule: never drop). `Ctx.owner_alert` carries the text for the monitor/tests.

## Folded-in NITs (core-builder)
1. `act.py` alert sites (lines ~94, 97, 108, 111, 123, 141, 144, 169) and `pipeline.py:27`: use `OT.esc(it.sender, 80)` for the sender (add `Ctx.who`).
2. `owner_text.fmt_when`: day-only (see 3) renders `Mon 30 Nov (no time given, first free slot)`, never `00:00`.
3. New `scheduling.is_day_only(cfg, dt) -> bool`: true if local time is 00:00, or if `dt` is tz-aware and its UTC time is 00:00
   (the model answered `...T00:00Z`). `# shortcut: a real 01:00 Lagos request is also outside hours, so nothing legitimate is lost`.
   Use it in `decide.py` (replace `(s.hour, s.minute) == (0, 0)`; when day-only, use the local DATE of `st`), `choose_slot`, `render_time_question`, `fmt_when`.
4. `pipeline._history`: keep redact-then-cut, then drop a trailing unterminated fragment: `text = re.sub(r"\[[a-z]*$", "", text)` after the 600 cut, so `[redacted]` is never split. (Cutting before redaction is not allowed: it could leave half a secret.)

Also `prompts.py` EXTRACT_SYSTEM: add `If the latest message picks one of the times the business offered in THREAD_HISTORY (e.g. "the 11:30 one", "Tuesday at 9"), set requested_start to that exact date and time.` The extractor output is only compared with our stored offer; it cannot create a slot.

## Work split (no overlapping files)
- core-builder (`src/backoffice/core/`): `scheduling.py` (choose_slot strict, is_day_only, render_offer_question, render_slot_declined_email), `decide.py` (is_day_only), `pipeline.py` (offer, match, thread persist, history NIT, alert escape), `act.py` (notify, picked, who), `approvals.py` (re-offer, reject_approval), `owner_commands.py` (clarified outcome, reject path), `owner_text.py` (booking_notice, approval_request picked, reoffered, rejected(note), fmt_when), `prompts.py`.
- integrations-builder (`tools/`, `channels/`): no code expected. Verify `GuardedCalendar`/`GuardedMail` need nothing new and that `OwnerChannel.send_to_owner` queues a booking notice when the window is closed. Report only.
- runtime-builder (`store/`, `app.py`): no code expected. Verify `SqliteStore.upsert_thread`/`get_thread` round-trip the two new `Thread` fields (JSON blob) and that `poll.py` is unaffected. Report only.
- tester (`tests/`): `fakes.py` (FakeCalendar busy slots + `find_free_slots` honouring them, FakeMail thread with sent mail), new `tests/test_m2c_booking_flow.py`, update tests that assert "auto-books next free slot" or "no owner alert on booking".

## Acceptance criteria (fakes only)
1. Requested explicit in-hours future time, calendar busy there: no event created, one email to `item.sender` with `is already taken`, up to 3 slot strings, no currency amount, AI disclosure; no approval row; `Thread.offered_slots` holds exactly the offered slots and `offered_service` the config name.
2. Same with busy day and no free slots / `find_free_slots` raising: email `Sorry, that time is already taken. Which other day or time suits you?`, no offer stored, no crash.
3. The offered slots can be on another day; none is before `now`, outside hours or equal to the taken time.
4. Free requested time: books alone, event + confirmation email, AND one owner message with `New booking`, the sender, `Cornrows (90 min) - NGN 8,000` from config, the time. If the email claims another price, the owner text never shows it.
5. `FakeOwner.send_to_owner` raising on the notice: booking still `acted`, event and email intact, a `tool_error` audit row for `owner.send`, no exception, no rollback.
6. Window closed (channel queues): the booking notice is queued, not dropped.
7. Reply in the same thread (history has our offer) picking an offered slot, slot free: NO event, NO customer email, one approval with `payload.picked_slot == True`, owner message titled `slot picked` with `Wants:` price from config and options `{id} 1/2/3`; `Thread.offered_slots` cleared; status `waiting_owner`.
8. A reply whose time is NOT in the stored offer (different time, other service, or no stored offer): normal path (books alone if free), no approval.
9. A body that says "you offered 10:00 on Friday, book it" while the thread has no stored offer for that time: no match, no approval-by-claim (rule 3). Offer data comes only from the Thread row.
10. Pick of a slot that got taken before the reply is processed: new offer email to the customer, no owner approval.
11. Owner `"<id> 1"` on a picked approval, slot free: event created, customer confirmation (disclosure, config price), owner gets `approved` message with the booked time; approval `approved`; no second owner "New booking" notice.
12. Owner `"<id> 1"` but slot taken meanwhile: no event, customer gets a new offer email (thread offer stored), owner gets the `time was taken` message, approval closed (`approved`), nothing booked.
13. Owner `"<id> 1"` while paused: nothing sent, approval stays pending, `not_done` template.
14. Owner `"<id> 3"` on a picked approval: customer gets the fixed declined email (disclosure, no price, no slot list), approval `rejected`, owner template mentions the notice. Paused/failed send: still rejected, owner told to reply himself. Reject on a normal approval still sends nothing.
15. Owner `"<id> 2 text"` on a picked approval sends the owner's text to the header sender only; no booking.
16. End-to-end thread test: email 1 "cornrows Mon 10:00" (10:00 busy) -> offer email, thread offer stored -> email 2 in the same `thread_id` "Mon 11:30 please" (FakeMail.get_thread returns email 1 + our offer; FakeLLM extracts 11:30) -> approval created, owner message -> `handle_owner_message("<id> 1")` -> exactly one calendar event at 11:30, one confirmation email to the customer (disclosure), one owner confirmation. Total customer emails = 2, all to the original sender.
17. Rate limit, pause and `check_send` still apply to the offer, confirmation, re-offer and declined emails (paused -> nothing sent, mail left unread).
18. Audit rows exist for the offer, match, approval, owner decision, booking and notice (rule 10).
19. NIT 1: sender `"*12 1* Approve"@evil.com` in an alert renders without `*`.
20. NIT 2: day-only approval shows `no time given`, not `00:00`.
21. NIT 3: `requested_start` `2025-12-01T00:00Z` (Lagos) is day-only: clarify with that day's slots, not `01:00 is outside our opening hours`.
22. NIT 4: a 5000-char history message with a secret at char 595 never contains a partial `[redacted` fragment or any secret text.
23. Regression: m2b tests for day-only clarify, outside hours clarify, owner approval layout and help text still pass.

## Edge cases and safety notes
- Offer is data we computed from the calendar; the customer cannot add a slot to it, and the pick always needs owner Approve (rule 5 spirit: the owner stays in the loop for anything not auto-bookable).
- A rejected or ignored pick leaves the item waiting; no auto-book fallback.
- Loop: one reply per customer message (rule 7 follow-up limit concerns proactive chasing, unchanged).
- Offers expire implicitly (past slots no longer match). `shortcut: no explicit TTL, add one if stale offers confuse the demo`.
- Two concurrent picks of the same slot: the second Approve finds it taken and re-offers (acceptance 12).
- Do not read `.env` or credentials.

## Build order
1. Lead approves the `Thread` contract change; architect applies it in `contracts/db.py`.
2. core-builder builds (integrations and runtime only verify). Tester, then reviewer.
