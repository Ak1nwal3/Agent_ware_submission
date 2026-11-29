# Review: M2 Owner loop

Plan: docs/plans/m2-owner-loop.md. Diff: `git diff HEAD` plus new files (twilio_whatsapp.py, approvals.py, owner_commands.py).
Owner decisions (pause exemption for owner messages, Approve only closes complaints and refunds, no prices in Edit text, no refunds ever) are taken as given. They are not findings.

Result: 3 BLOCKING, 9 NIT.

## What checks out
- Signature: the URL comes from `PUBLIC_BASE_URL + WEBHOOK_PATH`, never `request.url`. The HMAC-SHA1 is computed over the URL plus the sorted key+value pairs, compared with `hmac.compare_digest`, and an empty signature returns False. A missing `PUBLIC_BASE_URL` or `TWILIO_AUTH_TOKEN` gives 503, and a Console channel (no `verify_signature`) gives 403. It fails closed.
- Order: signature first, then `is_owner`, before `parse_inbound`. Media is downloaded only on the owner path, inside the background task, and only from `https://api.twilio.com/`. Credentials are not forwarded when a redirect points to the CDN.
- Non-owner messages: one audit row with `non_owner_command`, no content logged, no window update, no reply, nothing executed.
- No route lets email text approve anything. The owner grammar is a fixed regex with no LLM. The Edit recipient is always the stored header sender. Approve on a booking re-runs choose_slot, self_check, act_booking and the guarded send (pause, rate limit, disclosure), and the existing rollback covers the case where the event was created but the send failed.
- Monitor: all four routes use `require_token`. It returns 503 when the token is unset. Bearer and Basic go through `compare_digest` on bytes. On POST, a cross-site `Sec-Fetch-Site` or a foreign `Origin` is rejected (including `Origin: null`). All HTML is escaped. Queue bodies and audit rows are already redacted. `/health` returns no state. Twilio log lines redact the `AC…` SID.
- There is no delete, payment or refund path. The pause flag gates the poller, and customer sends, calendar writes and labels.

## BLOCKING

### B1. Two approvals of the same id can both execute (double booking and double email)
`src/backoffice/core/owner_commands.py:57-82` (owner: core-builder). `_handle` checks `ap.decision != "pending"` (line 62). It then runs `execute_approval`, which takes seconds (tone-check LLM, Calendar, Gmail), and only after that calls `decide_approval` (line 82). Each webhook runs its BackgroundTask in a separate threadpool thread. If the owner taps send twice, or Twilio redelivers, two tasks can both see `pending` and both book and email the customer. The tests only cover the case where the duplicate arrives after the first one finished.
Fix: serialize owner commands and re-read inside the lock.
```python
_LOCK = threading.Lock()
def handle_owner_message(msg, tools):
    with _LOCK:
        try: _handle(msg, tools)
        ...
```
`_handle` already re-reads the approval with `get_approval`, so the lock is enough. Tester: add a test with two threads sending "N 1" for the same booking approval, and assert one `create_event` and one `send`.

### B2. Owner messages near the end of the 24h window can be silently dropped
`src/backoffice/channels/twilio_whatsapp.py:76-78` (owner: integrations-builder). Outside the session window, Twilio's Messages API still accepts a free-form WhatsApp message (201). Error 63016 only arrives later, through a status callback. So the "exception → queue" fallback at lines 82-87 almost never fires. `_in_window()` is the only real guard, and it uses the full 24 h measured from when our webhook ran, which is later than Twilio's own timestamp. A message sent in the last seconds or minutes of the window is accepted, then dropped, with no queue entry, no monitor entry and no alert. The `FakeTwilioSend(fail=True)` test models a synchronous failure that the real API does not raise.
Fix: keep a safety margin, e.g. `<= timedelta(hours=23, minutes=30)`, with a comment `shortcut: no status callback; margin covers the async 63016 failure`. If time allows, also queue on a `status` of `failed` or `undelivered` in the create response.

### B3. "<id> 2" with no text writes no audit row
`src/backoffice/core/owner_commands.py:76-78` (owner: core-builder). Every other branch calls `log(...)`. This branch only calls `_say`. That breaks rule 10 and plan acceptance criterion 14 ("every owner command ... writes an audit row").
Fix: add `log("owner_edit_prompt", f"id {aid}", "edit needs text")` before `_say`.

## NIT
1. `src/backoffice/channels/twilio_whatsapp.py:63` (integrations-builder). `hmac.compare_digest` on `str` raises `TypeError` if the header contains non-ASCII, which gives a 500. That still fails closed, but it should be a 403. Fix: compare `.encode()` on both sides.
2. `src/backoffice/channels/twilio_whatsapp.py:100` (integrations-builder). `int(form.get("NumMedia"))` raises on a bad value. That aborts the background task, so the owner gets no reply and no audit row is written. Fix: `try/except ValueError: n = 0`.
3. `src/backoffice/channels/twilio_whatsapp.py:52-57,109` (integrations-builder). The 10 MB cap is checked after the whole file is downloaded. Fix: check `content-length`, or stream and stop at 10 MB.
4. `src/backoffice/app.py:107-110` (runtime-builder). If `deliver_queue()` raises (for example a store error), `handle_owner_message` never runs, and the owner's command is silently skipped. Fix: wrap `deliver_queue()` in `try/except` and audit the error. Two concurrent tasks can also deliver the same queued message twice. The B1 lock could cover this call too.
5. `src/backoffice/app.py:128` and `owner_commands.py:37` (runtime-builder, core-builder). The audit input id is a millisecond timestamp, but the plan says `whatsapp:<MessageSid>`. Fix: use `form.get("MessageSid")`. That also makes Twilio replays traceable.
6. `src/backoffice/app.py:120` (runtime-builder). The dict comprehension keeps one value per key. Twilio does not send repeated keys today, so this is fine. Add a comment `shortcut: assumes no repeated form keys`.
7. `src/backoffice/app.py:103` (runtime-builder). The "window closed" line is shown whether or not the window is open. The plan says to show it only when `last_owner_message_at` is None or older than 24 h. The page also lacks the queued `created_at` and the approval age.
8. `src/backoffice/core/pipeline.py:123` (core-builder). `waiting_owner` is never cleared after the owner decides. A later complaint in the same thread, or a complaint after an earlier booking approval in that thread, gets no holding reply. Fix: also check that the thread's `type` is `complaint` or `refund`, or reset the status in `owner_commands` once the approval is decided. Separately, line 131 is missing the trailing `"\n"` that the other `holding_note` values have.
9. `src/backoffice/core/owner_commands.py:81-83` (core-builder). If `decide_approval` raises after an `acted` result, the approval stays `pending`, and a second "N 1" would book again. That is rare. Fix: if the decide fails, alert the owner that the action was done and the approval should not be re-approved.

Not covered by M2 and still open: sandbox membership expires after 72 h, after which messages fail asynchronously (63015). The owner should rejoin before the demo, as the plan says. The live demo (acceptance criterion 16) was not verified by this review.

## Round 2 (final)

- B1 FIXED. `core/owner_commands.py:17,24`: `handle_owner_message` takes a module-level `threading.Lock` and runs `_handle` under it, and `_handle` re-reads the approval inside the lock, so the second "N 1" now sees "already decided". Deadlock check: nothing under the lock calls back into `handle_owner_message`. The lock is never taken again in the call chain (grep finds one use), and the `_say` in the exception handler runs after the lock is released. The poller does not take this lock. The lock is held during `execute_approval` and the Twilio sends (worst case about 2 x 15 s). That happens inside the BackgroundTask, after the 200 TwiML has been returned, so the webhook is never blocked. Only later owner commands wait their turn.
- B2 FIXED. `channels/twilio_whatsapp.py:21,80`: `WINDOW = 23h30m` is used by `_in_window`. The exception-to-queue fallback is kept as an extra safety net.
- B3 FIXED. `core/owner_commands.py:79-82`: an audit row `owner_edit:no_text` is written before the prompt.
- Probe: `tests/test_m2_owner_commands.py`, `test_m2_channel.py` and `test_m2_webhook.py` pass (58 tests).
- New BLOCKING: none. NIT 4 (`deliver_queue` in `app.py:109` runs outside the lock and can deliver twice when two tasks run at once) is still open and is not blocking.

Final: 0 BLOCKING open. M2 review clean (the live demo, acceptance criterion 16, is still unverified).
