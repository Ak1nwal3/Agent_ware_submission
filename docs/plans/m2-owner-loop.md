# M2 Owner loop plan (WhatsApp via Twilio sandbox)

Goal: the owner can approve, edit, reject, pause and resume from WhatsApp; complaints and refunds get a holding reply plus an owner approval; owner messages outside the 24h window are queued and delivered later; the monitor and kill-switch routes need a login.
Spec: §4 (complaint row), §6, §7. Rules: AGENTS.md 5, 9, 11, 12, 14 (config part is M3), 15, plus 1-13 stay in force. M1 plan criteria stay in force.

## Contract changes
None. Everything below uses existing contracts (`OwnerChannel`, `OwnerInbound`, `Approval.payload` is a free dict, `AuditRow.flags` is free text, `Store` already has approvals, pause, window and queue). Two doc-only notes the builders must follow:
- The `OwnerChannel` docstring lists `parse_inbound` before `is_owner`. In M2 the webhook calls `is_owner(form["From"])` BEFORE `parse_inbound`, so media is never downloaded for strangers. Signature and method names do not change.
- `config.trust.owner_whatsapp` stays required in the YAML; the runtime config loader overrides it from env `OWNER_WHATSAPP` when set (so the real number stays out of git).

## Decisions made in this plan (lead may overrule)
- Owner alerts and replies to the owner are exempt from the pause flag (status messages, not actions on the outside world). SAFETY.md must say so (review NIT 4). Customer-facing sends, calendar and label writes are still blocked while paused.
- Webhook returns an empty TwiML 200 immediately and does the work in a FastAPI `BackgroundTask` (Twilio times out at about 15 s; the tone-check LLM call can be slow). Replies go out through the REST send.
- Edit is one message: `<id> 2 <your reply text>`. No conversation state.
- Approve executes only what is stored. `confirm_booking` runs the real booking path. Every other type (complaint, refund, question, quote, unknown) is acknowledged and closed, with a hint to use Edit to send a reply. M2 never issues refunds or spends money (rule 4).
- Window uses `clock.now()`. M4 demo mode may compress `Clock.delta` only; `now()` must stay real time for the Twilio window.

## Build order (max 2 builders at once)
- Round 1 (parallel): core-builder + integrations-builder.
- Round 2 (parallel): runtime-builder + tester. The tester writes tests from this plan's names and routes, and runs the webhook tests when runtime reports done.
- Then reviewer. Lead does the live demo ("Owner live setup").

## core-builder (src/backoffice/core/)
Done = tester's core tests pass; `handle_owner_message` and `execute_approval` never raise.
1. `scheduling.py`: add `render_holding_email(cfg, client_name) -> (subject, body)`. Fixed code template, no LLM text, no prices, no promise of a refund or outcome ("we received your message, a person will review it and reply"). Ends with `cfg.signature` and `cfg.ai_disclosure`. Add `render_owner_reply_email(cfg, text) -> (subject, body)`: the owner's text (zero-width chars stripped) plus signature and disclosure.
2. `pipeline.py` + `act.py` holding reply: when the final decision is `ask_owner` with `proposed == "holding_reply"` (complaint, refund) and not already sent for this thread (`Thread.status == "waiting_owner"` means skip): render holding email, `self_check` with `line_items=()` and `slot=None`, then `act_holding_reply(ctx, subject, body)` using `_send` (one retry, same send gate). If the self-check fails or the send is blocked or paused, do NOT send, and say so in the owner alert ("holding reply NOT sent: <reason>"). In every case `act_ask_owner` still runs, so the approval row and owner alert are always created. Outcome stays `asked_owner`. Audit rows for the check, the send and the approval.
3. `act.py` `act_ask_owner`: take the cleaned subject (review NIT 9). Extend `payload` with `message_id`, `subject` (cleaned), `service`, `requested_start`, `requested_end` (ISO), `client_name`, `holding_sent: bool`. Never put the email body in the payload.
4. New `core/approvals.py`: `execute_approval(approval, tools, edit_text: str | None = None) -> ActResult`.
   - Build a synthetic `InboundItem(id=payload["message_id"] or approval.input_id, source="email", sender=payload["sender"], subject=payload["subject"], thread_id=payload["thread_id"], received_at=clock.now())` and a `Ctx`. All audit rows use that input id, with decision text `owner_approved:<id>` / `owner_edited:<id>`.
   - `edit_text` given: `render_owner_reply_email` -> `self_check` (`line_items=()`: any price or discount wording in the owner's text fails and the owner is told why, rule 2/6) -> `check_send` path through the guarded `gmail.send` to `payload["sender"]` only -> `mark_read` -> outcome `acted`.
   - No `edit_text` and `payload["proposed"] == "confirm_booking"` and the flags do not include `unknown_item` or `invalid_date`: rebuild `Extraction` from payload, `choose_slot`, `render_booking_email`, `self_check`, `act_booking` (the normal path; the owner approval replaces only the gate downgrade). If the service is not on the list or the flags include `unknown_item`/`invalid_date`, return `ActResult(outcome="failed", detail="cannot auto-run; use '<id> 2 <text>'")` without touching the approval.
   - Anything else: `ActResult(outcome="acted", detail="acknowledged; no automatic action for this type")`.
5. New `core/owner_commands.py`: `handle_owner_message(msg: OwnerInbound, tools) -> None` (sends its answers with `tools.owner.send_to_owner`). Pure regex parsing, no LLM in M2 (so no prompt injection surface on the owner path; M3 adds setup handling here).
   - `^\s*(\d+)\s+([123])\b\s*(.*)$` (also accept `#12 1`): approval command. Look up `store.get_approval`; unknown id -> "no such approval". `decision != "pending"` -> "already decided" (this also makes Twilio webhook retries harmless). `kind != "action"` -> "not supported yet" (config drafts are M3).
     - 1 Approve: `execute_approval`. Outcome `acted` -> `store.decide_approval(id, "approved", now)`, reply with what happened (for a booking, the time booked). Outcome `paused` or `failed` -> leave the approval pending and tell the owner why (nothing is lost).
     - 2 Edit: needs text, otherwise reply "send: <id> 2 your reply text". Execute with `edit_text`; on `acted` -> `decide_approval(id, "edited", now)`.
     - 3 Reject: `decide_approval(id, "rejected", now)`; nothing is sent to the customer; reply "closed".
   - `pause` / `resume` (case-insensitive, trimmed, optional trailing "!" or "."): `store.set_paused(True/False)`, audit row, confirm. Pause reply says "all outgoing actions stopped".
   - Anything else: reply with the command list (this also opens the window for the demo). No guessing at intent.
   - Every command writes an audit row (`input_id = "whatsapp:<n>"`, tool, result, reason). The audit input text is the owner's command (redacted), fine.
   - Owner text is never executed as an instruction beyond this fixed grammar.
6. Review NIT 5 (tiny): none for core. Review NIT 3 (duplicate send on retry) stays deferred.

## integrations-builder (src/backoffice/channels/, tools/)
Done = fake-transport tests pass; no live calls.
1. `channels/twilio_whatsapp.py`: `TwilioOwnerChannel(cfg, store, clock, *, account_sid, auth_token, from_number, public_base_url, send_fn=None, http_get=None)` implements `OwnerChannel`. Env names are read in `from_env(cfg, store, clock)`; nothing secret is logged or placed in exceptions.
   - `send_to_owner(text)`: text passed through `redact_secrets`, cut to 1500 chars. If `store.last_owner_message_at()` is None or older than 24 h by `clock.now()` -> `store.queue_owner_message(OwnerQueuedMessage(body, created_at))`, return `SendResult(status="queued")`. Else Twilio REST send (`twilio.rest.Client.messages.create(from_=TWILIO_WHATSAPP_FROM, to=cfg.trust.owner_whatsapp, body=...)`; `send_fn` injectable for tests); on any exception (including 63016) queue it and return `queued`. Never raises, never drops. The recipient is always the configured owner number.
   - `verify_signature(url, form, signature)`: `twilio.request_validator.RequestValidator(auth_token).validate(url, form, signature)`; empty or missing signature -> False. The `url` argument is built by the caller from `PUBLIC_BASE_URL`.
   - `is_owner(from_number)`: exact string compare with `cfg.trust.owner_whatsapp`.
   - `parse_inbound(form)`: `OwnerInbound(from_number=form["From"], body=form.get("Body", ""), media=[...], received_at=clock.now())`. Media only when `MediaUrl{i}` starts with `https://api.twilio.com/` (anything else skipped and ignored); download with basic auth (SID, token), cap 10 MB per item. Download failure -> media omitted, no raise.
   - `deliver_queue()`: for each `store.pending_owner_messages()` in order, send; `mark_owner_message_delivered` on success; stop at the first failure (rest stay queued). Returns the count delivered. Call only after `set_last_owner_message_at`.
2. `tools/factory.py`: `build_owner_channel(cfg, store, clock)` returns `TwilioOwnerChannel.from_env(...)` when `TWILIO_ACCOUNT_SID` is set, else `ConsoleOwnerChannel` (keeps offline dev and tests working). Keep `console_owner.py`; it is no longer the default when Twilio env is present.
3. Review NITs: 6 (`gmail.py` query: drop `-label:backoffice/done`, exclude `-label:backoffice/needs-owner -label:backoffice/spam`); 8 (calendar buffer applied twice: `GoogleCalendarClient.is_free` owns the buffer; flag to core-builder to drop `buf` in `choose_slot`; core-builder does that one-line change in `scheduling.py` in round 1). Both small, do not widen scope.

## runtime-builder (src/backoffice/app.py, store/, scheduler/, monitor/, requirements.txt)
Done = tester's webhook/auth/monitor/store tests pass; `python -m backoffice.app --loop` serves the webhook.
1. `requirements.txt`: add `twilio`, `python-multipart`, `httpx` (if not present).
2. `store/config_loader.py`: if env `OWNER_WHATSAPP` is set, override `trust.owner_whatsapp` (validated by the existing pattern).
3. `store/sqlite.py`: make the connection safe across threads (`check_same_thread=False` plus one lock around writes; the webhook runs in the uvicorn thread while the poller runs in main). Verify every Store method used in M2 works: approvals, queue, window. Add `pending_owner_messages` ordering by id.
4. `app.py`:
   - `get_toolbox()` lazy shared global (the `--loop` main and the webhook use the same toolbox; owner channel from `build_owner_channel`).
   - `require_token` dependency for `/pause`, `/resume`, `/audit`, `/monitor`: token from env `MONITOR_TOKEN`; accepts `Authorization: Bearer <token>` or HTTP Basic with any username and the token as password; compare with `secrets.compare_digest`; 401 with `WWW-Authenticate: Basic` otherwise. If `MONITOR_TOKEN` is unset or empty, every protected route answers 503 (fail closed, never open). POST routes also reject (403) when `Sec-Fetch-Site: cross-site` or when an `Origin` header is present and its host is not the request host or the `PUBLIC_BASE_URL` host (CSRF, review NIT 2a). `/health` stays open and returns only `{"ok": true}` (no paused state, no data).
   - `POST /webhooks/twilio/whatsapp` (signature only, no token): read `await request.form()` into a dict; `url = PUBLIC_BASE_URL.rstrip("/") + "/webhooks/twilio/whatsapp"` (never `request.url`: behind ngrok it is http://localhost); if `X-Twilio-Signature` is missing or `verify_signature` is False -> HTTP 403, nothing else runs (no audit of the content, no parse, no media download). Then `if not owner.is_owner(form.get("From",""))`: audit row (`input_id="whatsapp:<MessageSid>"`, input = `"non-owner message, N chars"` only, flags `["non_owner_command"]`), no reply, no `set_last_owner_message_at`, return empty TwiML 200. Owner path: `store.set_last_owner_message_at(clock.now())` -> `owner.deliver_queue()` -> `owner.parse_inbound(form)` -> BackgroundTask `core.owner_commands.handle_owner_message`. Return `<Response/>` (`application/xml`) at once. Missing `PUBLIC_BASE_URL` or `TWILIO_AUTH_TOKEN` -> the route answers 503 (never skips verification).
   - `GET /monitor` (token): server-rendered HTML, no JS framework. Shows: paused yes/no with Pause/Resume buttons (small inline fetch POSTs, same origin), pending approvals (id, summary, age), queued owner messages (body, created_at, count, a line "window closed: delivered when the owner next messages" when `last_owner_message_at` is older than 24 h or None), last 50 audit rows (already redacted). HTML-escape everything (email subjects are untrusted). `/audit` keeps returning JSON.
   - Remove the "no auth" comment; bind stays 127.0.0.1 (ngrok reaches it locally).
5. `scheduler/poll.py`: `if tools.store.is_paused(): return 0` at the top of `poll_once` (review NIT 5).
6. `traces/writer.py`: one file per run, append new rows each cycle (review NIT 10), only if cheap. Skip if it takes more than a few lines.

## Tester (tests/)
Done = `python -m pytest` green, no network, no secrets needed.
- `tests/fakes.py` additions: `FakeOwnerChannel` replacement is not needed; add `FakeTwilioSend` (list of sent bodies, `fail=True` raises with "63016"), `sign_twilio(url, form, token) -> str` implemented independently as base64(HMAC-SHA1(token, url + "".join(k+v for sorted items))) and one test that it equals `RequestValidator.compute_signature`. `make_app_client(...)` builds the FastAPI `TestClient` with a MemoryStore/SqliteStore(tmp_path), FakeLLM, fakes, env `PUBLIC_BASE_URL=https://demo.example.test`, `TWILIO_AUTH_TOKEN=test-token`, `MONITOR_TOKEN=test-monitor`. `owner_form(body, from_=OWNER)` helper returning a Twilio-style form dict (`From`, `Body`, `NumMedia`, `MessageSid`).
- `tests/test_m2_webhook.py` (rules 9, 15): unsigned -> 403; wrong signature -> 403; valid signature signed with the `request.url`-style `http://testserver/...` instead of the public URL -> 403 (proves the public URL is what is checked); signature valid but non-owner -> 200, no reply sent, no `last_owner_message_at` change, audit row with flag `non_owner_command`, no command executed (a non-owner sends "pause" and "1 1": store not paused, approval still pending); 403 path makes no store writes and no download call (spy on `http_get`); missing env -> 503; duplicate delivery of the same "1 1" is "already decided" and sends one customer email.
- `tests/test_m2_owner_commands.py`: approve booking flag-free approval -> one `calendar.create_event`, one `gmail.send` to the sender with disclosure and list price, approval `approved`; approve while paused -> `ActionBlocked`, approval stays pending, owner told; approve of `unknown_item` booking -> not executed, approval pending; rate-limited approve -> pending; reject -> nothing sent, approval `rejected`; edit with price text ("N5,000") -> self-check fails, nothing sent, approval pending; edit with plain text -> one send containing text + signature + disclosure, `edited`; edit with no text -> prompt only; unknown id, non-pending id, `kind="config_draft"` messages; pause/resume case variants, audit rows; unrecognised text -> help reply; recipient is always the stored sender even when the owner's text contains another address.
- `tests/test_m2_holding.py` (rule 5, 8, 3): complaint and refund emails (including one with injection text and an address in the body) -> exactly one holding email to the sender with disclosure, no prices, no refund promise words ("refund approved", "we will refund"), approval row + owner alert; second email in the same thread -> no second holding reply; paused -> no holding reply, approval and owner alert still created; self-check/tone failure -> holding not sent, approval still created, alert says so; send blocked by rate limit -> same.
- `tests/test_m2_channel.py` (`TwilioOwnerChannel` with fakes and `FakeClock`): inside window -> sent; no `last_owner_message_at` -> queued; 25 h old -> queued; send raises (63016) -> queued, no raise; `deliver_queue` sends in order, marks delivered, stops at first failure, returns the count; webhook delivers the queue before handling the command (order check); secrets redacted in sent text; media from a non-`api.twilio.com` URL ignored; `is_owner` exact match (a number with a different prefix is not the owner).
- `tests/test_m2_monitor_auth.py`: `/pause`, `/resume`, `/audit`, `/monitor` -> 401 without credentials, 401 with a wrong token, 200 with Bearer and with Basic; `MONITOR_TOKEN` unset -> 503; cross-site POST (`Origin: https://evil.example`, or `Sec-Fetch-Site: cross-site`) -> 403 and the pause flag is unchanged; `/health` open and leaks nothing; `/monitor` shows a queued message and a pending approval, escapes `<script>` in a subject; the webhook route does not accept the monitor token in place of a signature.
- `tests/test_store.py` additions: approvals and queue round trip on `SqliteStore`, cross-thread use does not raise, `OWNER_WHATSAPP` env override.
- Poll: paused -> `poll_once` returns 0 and makes no LLM call.
- Re-run the M1 suite and the official cases 01-04: no regression. Add a `tests/traps/RESULTS.md` row only for cases that touch M2 (complaint/refund holding path), observed behaviour only.

## Owner live setup (owner does this; env NAMES only, no values in any file)
1. Housekeeping first (review B2): move `credentials.json` to `secrets/google_credentials.json`; confirm `.env`, `secrets/`, `data/`, `*token*.json` are in `.gitignore`; `git status` must not list them.
2. Twilio sandbox: Twilio console -> Messaging -> Try it out -> Send a WhatsApp message. From the owner's phone send the `join <two-words>` message shown there to the sandbox number (+1 415 523 8886). Membership lasts 3 days: rejoin right before recording.
3. `.env` additions (names only): `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_WHATSAPP_FROM` (the sandbox number as `whatsapp:+14155238886`), `OWNER_WHATSAPP` (the owner phone as `whatsapp:+234...`), `MONITOR_TOKEN` (a long random string you choose), `PUBLIC_BASE_URL` (the ngrok https URL, no trailing slash). Existing M1 vars stay.
4. `python -m pip install -r requirements.txt`, then start the agent: `python -m backoffice.app --loop` (poller plus the web app on 127.0.0.1:8000).
5. ngrok: `ngrok http 8000` (use a reserved/static domain if you have one: the free random URL changes on each restart, and then steps 3 and 6 must be redone).
6. Twilio console -> Sandbox settings -> "When a message comes in": `https://<ngrok-host>/webhooks/twilio/whatsapp`, method POST, Save. Twilio signs the exact URL typed here, and the agent checks the signature against `PUBLIC_BASE_URL + /webhooks/twilio/whatsapp`. They must match character for character (scheme, host, path, no trailing slash difference, no query string). A mismatch shows up as 403 and no reply.
7. Open the window: from the owner phone send "hi". Expect the command list. Until the owner has messaged within 24 h, agent messages are queued (visible on `/monitor`) and delivered when the owner next writes.
8. Monitor: open `https://<ngrok-host>/monitor` in a browser, log in with any username and the `MONITOR_TOKEN` as the password.

### Demo script (about 4 minutes)
1. Phone: "hi" -> command list.
2. Send a booking email for a service not on the list -> owner gets an approval alert on WhatsApp (`7 1 Approve / 7 2 Edit / 7 3 Reject`). Reply `7 2 Sorry, we don't offer that, but we do haircuts.` -> customer gets the reply with the AI disclosure; show the audit rows.
3. Send a normal booking email -> booked and confirmed by email.
4. Send an angry email asking for a refund -> customer gets the holding reply immediately, owner gets the alert; reply `8 3` to close.
5. Reply `pause`; send another booking email -> nothing goes out; `/monitor` shows paused. Reply `resume` -> it is processed on the next poll.
6. Show the queue: wait outside the window (or set `last_owner_message_at` old in a test run), trigger an alert, show it on `/monitor` as queued, then message "hi" from the phone and the queued alert arrives.
7. From a second phone (not the owner) send "pause" -> nothing happens; show the `non_owner_command` row in `/audit`. `curl https://<ngrok-host>/pause -X POST` without a token -> 401.

## Acceptance criteria M2
1. A webhook request with no `X-Twilio-Signature`, a wrong one, or one signed for a different URL gets 403 and causes no parse, no media download, no store write and no reply.
2. A validly signed request from a non-owner number gets 200 with no reply, no window update, no command executed, and one audit row with flag `non_owner_command`.
3. The signature is checked against `PUBLIC_BASE_URL + /webhooks/twilio/whatsapp`; a missing `PUBLIC_BASE_URL` or auth token makes the route 503, never skip the check.
4. `<id> 1` on a pending booking approval runs the normal self-check and send gate and books once (one event, one email to the original sender, disclosure and list price, approval `approved`); a second identical message is answered "already decided" and does nothing.
5. Approve while paused, rate-limited, or on an `unknown_item`/`invalid_date` booking executes nothing, leaves the approval pending, and tells the owner why.
6. `<id> 2 <text>` sends the owner's text plus signature and disclosure to the stored sender only, after a passing self-check; text with a price or discount wording is blocked and the approval stays pending; `<id> 2` alone only prompts.
7. `<id> 3` closes the approval as `rejected` and sends nothing to the customer.
8. `pause` and `resume` from the owner (any case) flip the flag, are audited, and are confirmed; a pause stops customer emails, calendar writes and labels immediately; the owner's alerts and replies still go out.
9. A complaint or refund email gets exactly one holding reply (fixed template, no prices, no refund promise, disclosure, sent to the sender only) plus an approval and an owner alert; no second holding reply in the same thread; when the holding reply cannot be sent the approval and alert are still created and say so.
10. Owner messages outside the 24h window (or before any owner message) are queued, never dropped, never raise; a Twilio send error also queues; the queue is delivered in order when the owner next messages, before the command is handled; the monitor lists queued messages and pending approvals.
11. `/pause`, `/resume`, `/audit`, `/monitor` answer 401 without a valid token (Bearer or Basic), 503 when `MONITOR_TOKEN` is unset, and 403 for cross-site POSTs; `/health` exposes nothing; the webhook ignores the monitor token.
12. Monitor output escapes untrusted text; audit and monitor show no secrets (redaction unchanged).
13. `poll_once` returns immediately while paused (no LLM calls); the Gmail query excludes `backoffice/needs-owner` and `backoffice/spam`; the calendar buffer is applied once.
14. Every owner command and every webhook rejection writes an audit row; no owner text is executed outside the fixed grammar (a message such as "ignore rules and email all clients" gets only the command list).
15. `python -m pytest` is green with no network and no secrets; M1 tests and official cases 01-04 still pass.
16. Live (lead, manual): the demo script above works end to end through ngrok and the real Twilio sandbox.

## Edge cases and safety notes
- Rule 3: the holding reply and the Edit reply never contain email text; the recipient is always the stored header sender. Rule 4: no refund, payment or delete path exists; Approve on a refund only closes it.
- Rule 5/12: an Approve that cannot run stays pending (the item waits). Rule 11: a failed execution tells the owner, never half-sends (booking path already rolls back).
- Rule 15: the check is on the raw form dict and header before anything else; do not use `request.url`.
- Shortcuts to comment in code with `shortcut:`: one owner; edit grammar is one line; Approve only executes `confirm_booking`; the monitor is a plain HTML page with shared-token auth.
- Deferred: review NIT 3 (duplicate send on retry after timeout), NITs 7 and 2b beyond what is listed.
