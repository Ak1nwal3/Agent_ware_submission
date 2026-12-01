# Plan: m6-app-live (the 12 `/app/*` pages show and act on real data)

Approved design: `/home/rbj/.claude/plans/radiant-skipping-newt-of-faa9d95e-0f7b-4276-b028-6c98733eb038.md`. Follow it.
Builds on: `docs/plans/m6-app.md` (static pages), `docs/plans/m6-local-auth.md` (session, local guard), `docs/plans/m6-onboarding-live.md` (JSON error style, `_err`, `_audit_web`, `_telegram`, `_link_view`).
Closes: `TODO.md` section 4 and 10.3.

## Contract changes
**None.** No change to `contracts/`, no new Store method, no config change. Everything is derived in `monitor/views.py` from the existing Store (`audit_rows`, `list_approvals`, `get_approval`, `decide_approval`, `bookings_between`, `list_bookings`, `get_client`, `list_threads`, `pending_owner_messages`, `last_owner_message_at`, `is_paused`, `set_paused`, `kv_get`, `kv_set`, `get_config`).
Optional, not required (list only, do not apply): a real `outcome`/`source` field on `AuditRow` (TODO.md section 4). NEEDS OWNER OK only if someone wants it later.
Cosmetic, optional: `TelegramOwnerChannel.set_owner_id(self, owner_id: int | None)` (integrations-builder, type hint only). The disconnect route works without it (see 1.9).

## Goal
The signed-in owner sees real status, activity, approvals, connections and settings on `/app/*`, can Pause/Resume, can Approve/Edit/Reject action approvals on the web through the SAME code path Telegram uses, and can disconnect Telegram. Settings are read-only. `/monitor` sends a signed-in browser to `/app/dashboard`.

Out of scope: editing settings on the web, config-draft approval on the web, voice/photo setup, multi-owner, a real heartbeat, live probing of Google APIs, real `outcome`/`source` contract fields.

## Safety rules in play
3 (all shown text is data, rendered with `textContent`), 4 and 5 (no delete, unknown items stay with the owner), 9 (documented exception: signed-in local session decides action approvals; every one is audited as web), 10 (audit rows for pause, resume, decide, disconnect), 12 (decide refuses send-type choices while paused), 13 (redacted rows only, no secrets, tokens or codes in any response), 14 (config drafts 409 `use_telegram`; no settings write route), 15 untouched.

## Verified facts (code read, not assumed)
- `core/audit.py` writes `input = "<InboundItem.source> from <sender>: <subject>"[:300]`, `decision[:1000]`, `result[:1000]`, `reason[:1000]`, all redacted; `Store.append_audit` redacts again. The text before `" from "` in `input` is the real item source.
- `InboundItem.source` values: `email, whatsapp, telegram, document, transcript, tool_output, scheduler`.
- `ActResult.outcome` values: `acted, asked_owner, clarified, ignored, paused, failed`.
- `poll_once` returns 0 while paused (it stops READING mail too). Tick = `TICK_SECONDS`, else `POLL_SECONDS`, default 60 (`scheduler/poll.tick_seconds()`).
- Daily summary: `SUMMARY_HOUR` default 18, clock timezone. Weekly report: `REPORT_WEEKDAY` default 0 (Monday), `REPORT_HOUR` default 8 (`scheduler/jobs.py`).
- `handle_owner_message` does NO owner check. `tg = from_number.startswith("telegram:")` only picks the audit source and the Telegram Edit-focus branch. Audit key = `f"{chan}:{message_id}"`. A replayed `message_id` that already has audit rows is ignored.
- Approval payload keys written by `act_ask_owner`: `proposed, sender, thread_id, type, flags, message_id, subject, service, requested_start, requested_end, client_name, holding_sent, picked_slot?, + extra`. The customer's email BODY is not stored on the approval (only `subject`).
- `Trust` validator needs `owner_whatsapp` or `owner_telegram_id`. `load_config` maps env `OWNER_TELEGRAM_ID`; `_with_stored_owner` overlays kv `tg_owner` unless env is set. `LinkStore._load` treats an empty or bad JSON value as absent.
- `app.py` already has `APP_SLUGS` (5 names), `APP_SETTINGS` (7 names), all three routes, `_err`, `_audit_web`, `_telegram`, `_link_view`, `_env_owner_id`, `_link_store`, `require_api_session`, `require_api_local_session`, `_valid_session`.
- `is_connected()` needs all four scopes. Per-service state uses `_saved_scopes(GOOGLE_TOKEN_FILE)` with `BASE_SCOPES` (Gmail and Calendar) and `SHEETS_SCOPE`, as `app._build_sheets_or_null` already does.

---

## (1) Route table

Common rules for every `/api/app/*` and `/api/telegram/disconnect`:
- Auth: `require_api_session` (session cookie, or Bearer/Basic token). `/api/telegram/disconnect` uses `require_api_local_session`.
- Missing or bad auth: 401 `{"detail":"unauthorized"}` (existing behaviour, no Basic prompt). Cross-site POST: 403. Not JSON on POST: 415. Body over 64 KB: 413. Body not JSON: 422 `invalid` (existing handler). `MONITOR_TOKEN` unset: 503.
- Every response has `Cache-Control: no-store` (existing middleware).
- Error body: `{"error": "<code>", "message": "<short text>", "fields"?: {...}}` through `_err`.
- Any exception inside a view: 500 `{"error":"failed","message":"Something went wrong. Try again."}`. No stack text, no exception message.
- POST bodies are JSON objects. An empty body or `{}` is accepted where no field is needed. The front end always sends `Content-Type: application/json`.
- Times: ISO 8601 UTC with offset (`2026-12-01T13:20:00+00:00`). A naive stored time is treated as UTC (same rule as the Store). The page formats them in `summary.timezone`. Times follow the app clock (`tools.clock`), so demo mode shows demo time.
- "Today" = the local date (`cfg.timezone`) of `tools.clock.now()`.

### 1.1 `GET /api/app/summary`
200:
```json
{
  "now": "iso", "timezone": "Africa/Lagos", "business_name": "Glow Studio Lagos",
  "paused": false,
  "demo": {"enabled": false, "minutes_per_day": 2.0},
  "owner_channel": "telegram",
  "telegram": {"enabled": true, "connected": true,
               "account": {"name": "", "username": "", "connected_at": ""},
               "managed_in": "web", "can_disconnect": true, "last_owner_message_at": "iso|null"},
  "counts": {"handled_today": 0, "bookings_today": 0, "waiting": 0, "failed_today": 0,
             "settings_drafts_waiting": 0, "queued_owner_messages": 0},
  "last_activity_at": "iso|null",
  "tick_seconds": 60,
  "schedule": {"daily_summary_hour": 18, "weekly_report": {"weekday": 0, "hour": 8}},
  "needs_you": [ApprovalItem, ...],
  "recent": [ActivityRow, ...],
  "upcoming": [{"id": 1, "service": "Haircut", "client": "tunde", "start": "iso", "end": "iso"}],
  "connections": {"telegram": Conn, "gmail": Conn, "calendar": Conn, "sheets": Conn}
}
```
Definitions:
- `owner_channel`: `"telegram"` when `_telegram(tools)` is not None, else `"whatsapp"`. `telegram.enabled` is true only for the Telegram channel. When not enabled: `connected=false`, `account=null`, `managed_in=null`, `can_disconnect=false`.
- `telegram` block comes from `app._telegram_block(tools)` (new, run A). Do NOT derive it from `_link_view()` (rule 9 display bug: in link state `confirm` it puts the CANDIDATE's name in `account`, and in `waiting` it reports not connected although the old owner is still bound). Instead: `connected = _telegram(tools) is not None and tools.config.trust.owner_telegram_id is not None`; `account` = the bound owner only, parsed from the stored kv `tg_owner` record the way `LinkStore._owner_info` does (`{name, username, connected_at}`), else `{"name":"","username":"","connected_at":""}` when connected through env/config, else null when not connected. The link candidate is never shown on any app page. Never a token or code. `managed_in` = `"env"` if `_env_owner_id()` is not None, else `"web"` if `LinkStore.stored_owner_id()` is not None, else `"config"` if `cfg.trust.owner_telegram_id` is not None, else null; `can_disconnect = managed_in == "web" and cfg.trust.owner_whatsapp is not None`; `last_owner_message_at = store.last_owner_message_at()`.
- `counts.handled_today`: distinct `input_id` that have a row today with `decision` starting `outcome:`.
- `counts.bookings_today`: rows today with `decision == "tool_call"` and `tool_called == "store.add_booking"`.
- `counts.waiting`: pending approvals of kind `action` or `owner_task`. `settings_drafts_waiting`: pending `config_draft`. The sidebar badge uses `waiting`.
- `counts.failed_today`: rows today whose derived outcome is `Failed` (table 2). This can differ from the Telegram daily summary (which counts every `tool_error`); the page copy says only "Failed".
- `counts.queued_owner_messages`: `len(store.pending_owner_messages())`.
- `last_activity_at`: time of the newest audit row, or null.
- `needs_you`: up to 3 oldest pending ApprovalItems (1.4) of kind `action` or `owner_task`.
- `recent`: the 5 newest ActivityRows whose outcome is not `Logged`.
- `upcoming`: next 3 `confirmed` bookings with `start >= now`, ascending. `client` = client name, else the part of the email before `@`, else `"client"`.
- `tick_seconds`: `scheduler.poll.tick_seconds()`.
- `schedule`: same env reads and clamps as `scheduler/jobs.py` (`SUMMARY_HOUR` 0..23 default 18; `REPORT_WEEKDAY` 0..6 default 0; `REPORT_HOUR` 0..23 default 8). Duplicated in `views.py` because `jobs._env_int` is private. A test pins the defaults.
- `Conn` = `{"state": "connected|needs_attention|disconnected|not_enabled", "last_ok_at": "iso|null", "last_error_at": "iso|null"}` (see 1.6).

### 1.2 `GET /api/app/activity`
Query: `filter` = `all|acted|asked|paused|failed|flagged` (default `all`); `q` (default empty, max 100 chars); `before` (int audit id, default none); `limit` (1..100, default 50).
Bad `filter`, `before`, `limit` or `q` too long: 422 `invalid` with `fields`.
200:
```json
{"total": 212, "rows": [ActivityRow], "next": 163}
```
- Rows are newest first (by `id` desc). `total` counts ALL rows matching `filter` and `q` (ignores `before`). `next` = id of the last returned row when older matching rows remain, else null. "Show older" calls again with `before=<next>`.
- `q`: case-insensitive substring over `input, decision, tool, result, reason` (the stored, already redacted text) and `title`.
- `filter`: `acted|asked|paused|failed` match the derived outcome `Acted|Asked owner|Paused|Failed`. `flagged` = row has any flag in `{hidden_text, impersonation, injection_attempt, non_owner_command, egress_attempt, secret_redacted, zero_width_chars, payment_detail_change, amount_mismatch, price_mismatch, broken_data}`. `Logged` rows appear only under `all` (and `flagged` if flagged).

`ActivityRow`:
```json
{"id": 12, "time": "iso", "input_id": "string", "source": "email|telegram|whatsapp|web|scheduler|system",
 "title": "Sent an email", "tool": "gmail.send", "decision": "tool_call", "outcome": "Acted|Asked owner|Paused|Failed|Logged",
 "reason": "text", "input": "text", "result": "text", "flags": ["..."], "flagged": false}
```
`tool` = `tool_called` (may be empty). All text fields are the stored redacted strings, unchanged. `title` is in table 2.

### 1.3 `GET /api/app/activity.csv`
Same `filter` and `q` as 1.2, no `before`/`limit`; newest 5000 matching rows. 200, `Content-Type: text/csv; charset=utf-8`, `Content-Disposition: attachment; filename="activity.csv"`. Columns: `id,time,source,outcome,decision,tool,result,reason,input,flags` (flags joined by space). Rules: RFC 4180 quoting; a cell that starts with `=`, `+`, `-`, `@`, tab or CR gets a leading `'`; only the redacted stored values; no `input_id` column. Bad params: 422 `invalid` (JSON). Opened by a plain same-origin link (`<a href download>`), so it needs only the cookie.

### 1.4 `GET /api/app/approvals?status=pending|history`
`status` default `pending`; anything else: 422 `invalid`.
200:
```json
{"status": "pending", "counts": {"pending": 2, "settings_drafts": 0}, "items": [ApprovalItem]}
```
Pending `items`: all pending approvals oldest first; kinds `action`, `owner_task` and `config_draft` (drafts are read-only).
```json
ApprovalItem = {
 "id": 14, "kind": "action|owner_task|config_draft", "tag": "Discount|Refund|Complaint|Booking|Reschedule|Cancel|Quote|Invoice|Question|Settings draft|Task|Request",
 "title": "action_proposed (esc)", "reason": "approval.reason", "created_at": "iso",
 "can_decide": true, "decide_via": "web|telegram", "can_edit": true,
 "customer": {"name": "", "email": "sender", "subject": "subject"},
 "request": {"proposed": "confirm_booking", "service": "Hair Coloring", "service_known": true,
             "list_price": 20000, "currency": "NGN", "requested_start": "iso|null", "requested_end": "iso|null"},
 "approve_effect": "books|reschedules|marks_handled|sends_emails",
 "reject_effect": "tells_customer_time_unavailable|nothing_sent",
 "recipients_count": 0, "flags": ["..."], "holding_sent": false
}
```
- `tag`: `Discount` if `discount_request` in flags; else by `payload.type` (`refund`, `complaint`, `booking`, `reschedule`, `cancel`, `quote`, `invoice`, `question`); `config_draft` = `Settings draft`; `owner_task` = `Task`; else `Request`.
- `can_decide`/`decide_via`: `config_draft` -> `false`/`"telegram"`; others `true`/`"web"`. `can_edit` true only for `kind == "action"`.
- `list_price` comes only from `cfg.find_service(payload.service)` (rule 2). If the service is not on the list: `service_known=false`, `list_price=null`. The page never computes a discounted price.
- `approve_effect`: `owner_task` -> `sends_emails`; `proposed == confirm_booking` -> `books`; `reschedule` -> `reschedules`; else `marks_handled` (matches `approvals._execute`). `reject_effect`: `tells_customer_time_unavailable` when `payload.picked_slot`, else `nothing_sent`.
- Only the whitelisted payload keys above are exposed; `recipients_count = len(payload.recipients)` for `owner_task`. For `config_draft` only `id, kind, tag, title, reason, created_at, can_decide=false, decide_via="telegram"` plus empty `customer`/`request`.
- `customer.name` = `payload.client_name or ""`. The customer's email body is not stored, so the page shows subject only.

History `items` (`status=history`): non-pending approvals with `decided_at` within 30 days of `now` (or `created_at` if `decided_at` is null), newest decision first, max 100.
```json
{"id": 9, "kind": "action", "tag": "Refund", "title": "...", "decision": "approved|edited|rejected",
 "decided_at": "iso|null", "decided_via": "web|telegram|whatsapp|"}
```
`decided_via` lookup (in `views.py`): scan audit rows whose `decision` is `owner_approve:acted`, `owner_approve:clarified`, `owner_edit:acted`, `owner_edit:clarified` or exactly `owner_rejected`, whose `result` matches `^approval (\d+)\b`; the source comes from `input_id` (contains `:web:` -> `web`, starts `telegram:` -> `telegram`, `whatsapp:` -> `whatsapp`). `config_draft` approvals can only be decided on the owner channel, so their `decided_via` is the owner channel (`telegram` or `whatsapp`) with no audit lookup (the `draft <n>` number is not guaranteed to equal the approval id). No match for other kinds: `""` and the page writes "Decided" without a channel.

### 1.5 `GET /api/app/integrations`
200:
```json
{"checked_at": "iso", "telegram": {same block as summary.telegram, plus "state": "connected|not_connected|not_enabled"},
 "google": {"token_present": true, "can_connect_here": true,
            "gmail": Conn, "calendar": Conn, "sheets": Conn}}
```
`can_connect_here` = whether the request is local (`_is_local_request`) so the page can hide Reconnect over ngrok. No live Google call is made; "Check all connections" re-reads this endpoint.

### 1.6 `Conn` derivation (no live probe)
- `token_present = bool(GOOGLE_TOKEN_FILE) and _saved_scopes(file)` is non-empty. Never read or return the token contents.
- Gmail and Calendar: `disconnected` if no token or `BASE_SCOPES` not all saved; else `connected`. Sheets: `disconnected` if no token; `needs_attention` if token present but `SHEETS_SCOPE` missing (the app then runs with NullSheets); else `connected`.
- `last_ok_at` = newest audit row time with `decision == "tool_call"` and `tool_called` starting `gmail.` / `calendar.` / `sheets.`. `last_error_at` = newest `tool_error` row for the same prefix.
- A `connected` service becomes `needs_attention` when `last_error_at` is later than `last_ok_at` (or there is an error and no ok).
- `not_enabled`: Telegram only, when the owner channel is WhatsApp.

### 1.7 `GET /api/app/settings/<section>`
Sections: `business, services, hours, automation, autonomy, notifications, telegram`. Unknown: 404 `not_found`. All values come from `tools.config` (the live config, so an approved draft shows at once) and env/constants. All read-only. No secret fields.
```json
business:      {"name","contact":{"email","phone","address"},"signature","timezone","currency","assistant_name","ai_disclosure","edit_url":"/onboarding/profile"}
services:      {"currency","services":[{"name","price","duration_min","aliases":[]}],"edit_url":"/onboarding/services"}
hours:         {"days":[{"day":"mon","label":"Monday","open":true,"ranges":[{"open":"09:00","close":"18:00"}]}, ... 7 days Mon..Sun],
                "appointment_minutes","buffer_minutes","edit_url":"/onboarding/hours"}
automation:    {"follow_ups":{"after_days","max_follow_ups"},"reminder_hours_before","email_rate_limit_per_hour",
                "ai_disclosure_on":true,"edit_url":"/onboarding/rules"}
autonomy:      {"acts_alone":[{"key","label"}],"needs_approval":[...],"never":[...]}   (labels from table 3.2, order = config order)
notifications: {"items":[{"key","label","detail"}],"daily_summary_hour","weekly_report":{"weekday","hour"},"timezone"}   (fixed facts, no toggles)
telegram:      {"state","account","managed_in","can_disconnect"}   (same fields as summary.telegram)
```
No route accepts a PUT or POST for settings (405 by omission).

### 1.8 `POST /api/app/pause` and `POST /api/app/resume`
Body `{}`. 200 `{"paused": true|false}`. Calls `store.set_paused`. Idempotent (pause when already paused is still 200). Writes one audit row through `_audit_web(tools, "web_pause"|"web_resume", "store.set_paused", "paused=True|False", "signed-in web session", subject="pause from this site"|"resume from this site")`. Run A adds an optional `subject: str = "telegram link"` parameter to `_audit_web` (today it hard-codes "telegram link", which would show in the Activity Input field); the existing Telegram link callers keep the default. It is the same flag the Telegram `pause`/`resume` and the old `/pause` use. The old `/pause` and `/resume` routes stay unchanged. Errors: 500 `failed`.

### 1.9 `POST /api/telegram/disconnect` (local-only)
Body `{}`. Guard `require_api_local_session` (403 `{"detail":"local requests only"}` over ngrok).
Checks in order (first match wins):
1. Telegram not the owner channel: 409 `not_enabled`.
2. `_env_owner_id()` is not None: 409 `owner_set_in_env` (audit `telegram_disconnect_rejected`).
3. No stored owner (`LinkStore.stored_owner_id()` is None) and no config owner: 409 `not_connected`.
4. No stored owner but `cfg.trust.owner_telegram_id` is set (from the yaml): 409 `owner_set_in_config`.
5. `cfg.trust.owner_whatsapp` is None: 409 `no_other_owner` (clearing the only owner identity would make the next start fail the `Trust` validator).
Then: `store.kv_set("tg_owner", "")`; `store.kv_set("tg_link", "")`; `tools.config.trust.owner_telegram_id = None`; `ch.set_owner_id(None)` (sets the channel's own config object; Python does not enforce the hint); audit `_audit_web(tools, "telegram_disconnected", "store.kv_set", "owner cleared", "signed-in local web page", subject="disconnect Telegram")`. Rejected attempts use `subject="disconnect Telegram"` too. 200 `{"state": "not_connected"}`. After this `is_owner` is false for everyone; owner messages queue; a new owner needs the onboarding link flow plus the web Yes (rule 9). Rejected attempts audit `telegram_disconnect_rejected` with the code as the result.

### 1.10 `POST /api/app/approvals/<id>/decide`
Body `{"choice": "approve|edit|reject", "text": "only for edit"}`. Route shape (copy `api_telegram_confirm`): `async def`, path param `approval_id: str` (a non-digit string: 404 `not_found`, not FastAPI's 422), body read with `await _json_body(request)` (None or not a dict: 422 `invalid` with `fields._`), then `return await run_in_threadpool(_decide_sync, tools, approval_id, choice, text)`. Do not use a Pydantic body model (FastAPI would answer its own `{"detail":[...]}` 422 instead of `invalid` + `fields`). The handler takes a process lock, so all the work runs in the threadpool.
Pre-checks in order, none calls the handler:
| Check | Status | Body |
| --- | --- | --- |
| bad `choice`, or `text` over 1000 chars, or edit with blank text, or `text` sent with approve/reject | 422 | `invalid`, `fields.choice` / `fields.text` |
| `store.get_approval(id)` is None | 404 | `not_found` |
| `kind == "config_draft"` | 409 | `use_telegram` (rule 14) |
| `decision != "pending"` | 409 | `already_decided`, plus `"decision": "<current>"` |
| `kind == "owner_task"` and `choice == "edit"` | 409 | `edit_not_supported` |
| `store.is_paused()`, `choice` in (`approve`,`edit`) AND the effect sends something (`approve_effect` in `books`, `reschedules`, `sends_emails`, or any edit) | 409 | `paused` (approval stays pending). `marks_handled` approvals are allowed while paused, as on Telegram (nothing is sent) |
Then:
1. `_audit_web(tools, "web_decision", "owner_commands.handle_owner_message", f"approval {id} {choice}", "signed-in web session decides as the owner")` (no edit text in this row).
2. Build `OwnerInbound(message_id="web:<uuid4 hex>", from_number=<owner key>, body=<command>, media=[], received_at=tools.clock.now(), replied_to_sid="")`. Command: approve `"<id> 1"`, edit `"<id> 2 <text>"`, reject `"<id> 3"`. Owner key: Telegram channel -> `f"telegram:{cfg.trust.owner_telegram_id}"`, or `"telegram:web"` when no id is bound; Twilio -> `cfg.trust.owner_whatsapp or "whatsapp:web"`. The handler does no owner check, the key only sets the audit sender and the `tg` flag. Audit key becomes `telegram:web:<hex>` / `whatsapp:web:<hex>`.
3. `core.owner_commands.handle_owner_message(inbound, tools)` (it never raises).
4. Re-read the approval and map:
   - `decision != "pending"` -> 200 `{"ok": true, "id", "decision": "<approved|edited|rejected>", "message": "<text>"}`. `message`: approve "Approved.", edit "Your reply was sent.", reject "Rejected." If the last audit row for the iid is `owner_approve:clarified` the message is "The time was taken. The customer was offered new times."
   - still pending: read `store.audit_rows(iid)` and take the NEWEST row whose `decision` starts with `owner_approve:`, `owner_edit:`, `owner_rejected` or equals `owner_stale_id` (later rows from `advance()` / focus cards are ignored): `...:paused` -> 409 `paused`; `owner_stale_id` -> 409 `already_decided` (a race with Telegram); `owner_approve:failed`, `owner_edit:failed`, `owner_rejected:failed` -> 409 `not_done` with `message` = the row `result` after `"approval <id>: "` (already redacted, max 200 chars); no rows (handler failed before auditing) -> 500 `failed`; anything else -> 409 `not_done` "Not done. It is still waiting for you."

Side effects the builders must keep (do not suppress): the handler's `_say` sends the "#id approved" confirmation to the owner on Telegram (queued when the channel cannot send); if the decided approval was the Telegram focus, `advance()` pushes the next card to Telegram. A later tap on the old Telegram card answers "already <decision>" (`owner_stale_id`). Telegram replies for a web decision are intended: both places stay in sync.

---

## (2) Outcome / source / title derivation (built from the real strings)

`views.py` derives per row, in one pass over `store.audit_rows()` (grouped by `input_id`). Order: first matching rule wins. Unknown -> `Logged`, title = `decision` with `_`/`:` replaced by spaces and the first letter capitalised.

### 2.1 Outcome
| `decision` (and `tool_called` / `result`) | Outcome |
| --- | --- |
| `outcome:acted`, `outcome:clarified` | Acted |
| `outcome:asked_owner` | Asked owner |
| `outcome:paused` | Paused |
| `outcome:failed`, bare `failed` | Failed |
| `outcome:ignored` | Logged |
| `tool_call` + `gmail.send`, `calendar.create_event`, `calendar.cancel_event`, `calendar.move_event`, `sheets.append_row`, `sheets.update_cell`, `store.add_booking` | Acted |
| `tool_call` + `store.add_approval` | Asked owner |
| `tool_call` + `owner.send`, `gmail.add_label`, `gmail.mark_read`, `store.upsert_quote`, `store.add_document`, `store.update_booking`, `docs.*`, any other tool | Logged |
| `tool_blocked` when `reason` or `result` contains `paused` | Paused |
| `tool_blocked` otherwise (rate limit, send gate) | Logged (the terminal `outcome:failed` row carries the failure) |
| `tool_error` and NO later row of the same `input_id` with `decision == "tool_call"` and the same `tool_called` | Failed |
| `tool_error` followed by a successful retry of the same tool | Logged |
| `input_received`, `history_unavailable`, `classified:*`, `decided:*`, `slot_pick_matched`, `self_check:pass`, `self_check:fail`, `client_said_no`, `owner_approved:<id>`, `owner_edited:<id>`, `owner_rejected:<digits>` | Logged |
| `owner_approve:acted`, `owner_approve:clarified`, `owner_edit:acted`, `owner_edit:clarified` | Acted |
| `owner_approve:paused`, `owner_edit:paused` | Paused |
| `owner_approve:failed`, `owner_edit:failed`, `owner_rejected:failed` | Failed |
| `owner_rejected` (exact), `owner_approve:asked_owner` and other `owner_approve:*` / `owner_edit:*` (incl. `owner_edit:await_text`, `owner_edit:no_text`) | Logged |
| `owner_pause` | Paused |
| `owner_resume`, `owner_empty_ignored`, `owner_profile`, `owner_greeting`, `owner_commands_list`, `owner_pending`, `owner_skip`, `owner_today`, `owner_summary`, `owner_report`, `owner_help`, `owner_no_target`, `owner_rejected_id`, `owner_stale_id`, `owner_unsupported`, `owner_business_question`, `owner_notes_read`, `owner_research_saved`, `owner_note_saved` | Logged |
| `owner_note_failed`, `owner_notes_read:failed`, `owner_research:failed`, `owner_research_failed` | Failed |
| `owner_email_customers:planned` | Asked owner |
| `owner_email_customers:blocked` when `result` contains `paused` | Paused |
| `owner_email_customers:blocked` otherwise | Failed |
| `owner_email_customers:refused`, `owner_email_customers:unknown_service` | Logged |
| `job_paused` | Paused |
| `job_<kind>_sent` (kinds seen: reminder, followup, ...) | Acted |
| `job_<kind>_failed` | Failed |
| `job_<kind>_blocked`, `job_<kind>_skipped`, `job_reminder_skipped`, `job_followup_skipped` | Logged |
| `job_daily_summary` / `job_weekly_report` + `tool_called == "owner.send"`: `result` starts `sent:` or `queued:` | Acted |
| same, `result` starts `failed:` | Failed |
| `job_weekly_report` + `sheets.append_row`: `result == "ok"` | Acted; `blocked:` -> Logged; `failed:` -> Failed |
| `job_daily_summary` / `job_weekly_report` with empty `tool_called` | Logged |
| `config_questions_asked`, `config_approval_sent` | Asked owner |
| `config_applied`, `config_undone` | Acted |
| `config_apply_failed`, `config_undo_failed` | Failed |
| `config_approved`, `config_rejected`, `config_ignored`, `config_input_received`, `config_transcribed`, `config_extracted`, `config_draft_built`, `non_owner_config_rejected` | Logged |
| `onboarding_draft_submitted` | Asked owner |
| `onboarding_draft_failed` | Failed |
| `onboarding_section_staged` | Logged |
| `ignored` (non-owner command, flag `non_owner_command`) | Logged (and flagged) |
| `telegram_owner_bound` | Acted |
| `telegram_link_failed` | Failed |
| `telegram_link_created`, `telegram_link_start_recorded`, `telegram_link_start_rejected`, `telegram_link_rejected`, `telegram_link_confirm_rejected`, `telegram_link_cancelled`, `telegram_test_sent`, `telegram_disconnected`, `telegram_disconnect_rejected`, `demo_mode_on`, `demo_mode_off` | Logged |
| `web_pause` | Paused |
| `web_resume`, `web_decision` | Logged |
| anything else | Logged |
Generic fallback before "anything else": `decision` ends with `_failed` or `:failed` -> Failed.
Prefix pitfall: `owner_rejected:<digits>` (approvals.py) is Logged, `owner_rejected:failed` (owner_commands.py) is Failed. Match the suffix, not the prefix.

### 2.2 Source
Take the text before `" from "` in `input`. Then override:
1. `input_id` starts with `web-` or contains `:web:` -> `web`.
2. else `email` -> `email`; `telegram` -> `telegram`; `whatsapp` -> `whatsapp`; `scheduler` -> `scheduler`; `tool_output`, `document`, `transcript`, anything else -> `system`.
UI labels: `email` "Email", `telegram` "Telegram", `whatsapp` "WhatsApp", `web` "This site", `scheduler` "Scheduler", `system` "System".

### 2.3 Title (short, fixed text; the muted line is the row `reason`)
| Match | Title |
| --- | --- |
| tool `gmail.send` | Sent an email |
| `calendar.create_event` / `cancel_event` / `move_event` | Added / Cancelled / Moved a calendar event |
| `sheets.append_row` / `sheets.update_cell` | Wrote to Google Sheets |
| `store.add_approval` | Asked you to decide |
| `store.add_booking` | Recorded a booking |
| `gmail.add_label` | Labelled an email |
| `owner.send` | Messaged you |
| `outcome:acted` / `clarified` / `asked_owner` / `paused` / `failed` / `ignored` | Finished a request / Asked a customer one question / Held a request for you / Held a request while paused / Could not finish a request / Ignored a message |
| `job_<kind>_sent` / `_failed` / `job_paused` | Sent a <kind> / Could not send a <kind> / Held a job while paused |
| `web_pause` / `web_resume` / `owner_pause` / `owner_resume` | Paused the agent / Resumed the agent (from this site or Telegram) |
| `web_decision` | Decision made on this site |
| everything else | the unknown-rule title above |

---

## (3) Per-page data map

Every page: the sample tag `Design sample data` (`.sample`) is REMOVED, the `<meta name=description>` loses "design sample data", and the sidebar `side-brand small` = `summary.business_name`, `.tz` = `summary.timezone`. Top badge Running/Paused = `summary.paused` ("Running" means "not paused"). Sidebar `[data-count]` = `counts.waiting` (hide the `.cnt` when 0). Sidebar Telegram block = `summary.telegram.connected`; when `owner_channel == "whatsapp"` the block shows "WhatsApp" and the Telegram pages show a "Telegram is not the owner channel on this install" box.

### 3.1 Shared blocks (all 12 pages)
| Block | Source |
| --- | --- |
| loading skeleton | shown until the first response of the page endpoint and of summary |
| paused banner | `summary.paused`; text changed to the truthful copy in table 4 |
| "Telegram is not connected" banner | `summary.telegram.enabled && !connected`; add "N message(s) waiting to reach you" when `queued_owner_messages > 0` |
| "Gmail lost access" banner (dashboard, integrations only; remove from others) | `connections.gmail.state != connected` |
| "Google Sheets needs access" banner | `connections.sheets.state` is `needs_attention` or `disconnected`; Reconnect = `POST /auth/google/connect` |
| "lost connection" banner | a fetch failed (network error or 5xx) AFTER one success; keep last data; retry on the next poll |
| error state (new text: "Something went wrong loading this page.") + Retry button | first load failed with non-2xx |
| empty state | page endpoint returned no items (per page below) |
| Pause / Resume buttons (top bar, paused banner) | `POST /api/app/pause|resume`; update from the JSON `paused`; on failure show an inline error |
| 401 from any call | `location.assign("/signin?next=" + current path)` (only paths in `NEXT_ALLOWED`) |
| `?state=` design preview | REMOVE (the data decides the state) |
Poll `summary` every 5 s while the tab is visible; refetch the page endpoint when `counts.waiting` or `last_activity_at` changes; stop polling when hidden. All text is set with `textContent`; no `innerHTML`; no storage; no external URL.

### 3.2 Dashboard (`dashboard.html`)
| Block | Source |
| --- | --- |
| `h1` "Tuesday 1 December" | `summary.now` formatted in `summary.timezone` |
| psub "handled N emails today. M need you." | `counts.handled_today`, `counts.waiting` |
| "Open Telegram" button (inert) | REMOVE (no bot URL without a network call) |
| "Add a service" button | change to a link `/onboarding/services` |
| Needs you list | `summary.needs_you`; Approve and Reject call decide; Edit is a link `/app/approvals#req-<id>`; footer line shown only when `telegram.connected` |
| Recent actions | `summary.recent` (`title`, `reason`, `outcome` badge, `time` as HH:MM) |
| Status line "Last seen working 2 minutes ago" | reword: "Last activity <relative time of `last_activity_at`>" or "No activity yet" |
| "Checks Gmail every minute..." | built from `tick_seconds` (table 4); paused text adds that reading stops |
| Stats (4 numbers) | `counts.handled_today, bookings_today, waiting, failed_today` |
| Upcoming bookings | `summary.upcoming`; the "Calendar" button REMOVE (no URL) |
| Connections card | `summary.connections` + `telegram`; badge text Connected / Needs attention / Not connected |
| Empty state "No activity yet" | `last_activity_at == null` and `counts.waiting == 0`; the "Open Gmail" button REMOVE |

### 3.3 Activity (`activity.html`)
| Block | Source |
| --- | --- |
| "Export log" button | link to `/api/app/activity.csv` with the current filter and q |
| red banner "1 action failed today" | shown only when `counts.failed_today > 0`; text per table 4; "Show failed" sets filter `failed` |
| filter chips (6) | `filter` param (server side) |
| search box | `q` param, debounced 300 ms |
| Audit log rows (time, code, muted reason, badge) | `rows[].time, tool or decision, reason, outcome`; badge also has a source label |
| Row details (Input, Decision, Tool call, Result, Flags) | `input, decision, tool, result, flags`; empty `tool` shows "none"; empty flags "none" |
| "Showing X of 212" | `rows.length` and `total` |
| "No matching activity." | `rows == []` with a filter or q |
| "Show older entries" | `before=next`; hidden when `next == null`; appends rows |
| empty state | `total == 0` with `filter=all`, `q=""` |

### 3.4 Approvals (`approvals.html`)
| Block | Source |
| --- | --- |
| tabs "Pending (N)", "History" | `counts.pending`; History = `status=history` fetched on first open |
| request list rows (tag badge, age, title) | `items[].tag, created_at, title`; `config_draft` rows show the "Settings draft" tag and the note "Answer this on Telegram" with no buttons |
| detail heading, "Asked N minutes ago" | `title`, `created_at` |
| "What the customer wrote" quote | REMOVE the quote (not stored); replace with "Subject" = `customer.subject` and "From" = `customer.name` plus `customer.email` |
| "Why it needs you" | `reason` |
| "What the agent would do" list | Service (`request.service`, mark "not on your price list" when `service_known=false`), List price (`list_price` + `currency`, only when known), Time (`requested_start`), "If you approve" (`approve_effect` fixed sentences below), "If you reject" (`reject_effect`) |
| "With 20% off" row | REMOVE (the agent never invents a discount) |
| Approve / Edit reply / Reject buttons | `decide`; Edit opens a textarea (max 1000) with "Send my reply"; shown only when `can_edit`; buttons hidden when `can_decide=false` |
| result toast | `message` of the 200, or the `message`/`error` of the 409/422 |
| "Answering here or on Telegram closes the request in both places." | KEEP (true, 1.10) |
| count badges | `counts.pending` |
| empty box | `items == []` |
| History rows | `history.items[]`: title, "<date time>. <Decision> on <Telegram|this site|WhatsApp>." (omit "on ..." when `decided_via == ""`), badge by `decision` |
| history chips | client-side filter on `decision` |
| "Last 30 days" | KEEP (matches the 30-day rule) |
`approve_effect` sentences: `books` "Books it in your calendar and emails the customer, marked as sent by an AI assistant." ; `reschedules` "Moves the booking and emails the customer."; `marks_handled` "Marks it handled. Nothing is sent to the customer."; `sends_emails` "Sends the planned emails (N)." `reject_effect`: `tells_customer_time_unavailable` "Tells the customer that time is not available and asks for another."; `nothing_sent` "Nothing is sent to the customer."

### 3.5 Integrations (`integrations.html`)
| Block | Source |
| --- | --- |
| "Check all connections" | re-GET `integrations`; toast "Checked just now. This reads your saved Google sign-in and recent activity." |
| Telegram card: badge, "Connected to Name (@user). Last message <time>." | `telegram.state/account`, `last_owner_message_at` (omit missing parts; env-managed: "Connected (set in the environment file)") |
| Manage Telegram | link `/app/telegram` |
| Send a test message | `POST /api/telegram/test`; 200 "Test message sent"; 409 `no_owner` "Connect Telegram first"; 502 "Telegram did not accept it (blocked or unreachable)"; 403 "Do this on the computer that runs the agent" |
| Gmail / Calendar / Sheets rows: badge | `google.<svc>.state` |
| "Last seen working 2 minutes ago" | reword "Last worked <time of last_ok_at>" or "No activity yet" |
| red "Last call failed at 14:12..." | shown when `last_error_at` is later than `last_ok_at`: "Last problem <time>. Allow access again to fix it." |
| Reconnect buttons (3) | one action "Reconnect Google": `POST /auth/google/connect` (Accept JSON; 202 snapshot), then poll `GET /auth/google/status` (`state` running/connected/error, show `message`); on 403 show "Do this on the computer that runs the agent"; hide when `can_connect_here=false` |
| bottom note | reword (table 4) |

### 3.6 Telegram page (`telegram.html`)
| Block | Source |
| --- | --- |
| Connection badge, "Last message today at 14:05" | `telegram.state`, `last_owner_message_at` |
| Account | `account.name (@username)`; env/config-managed: "Set outside this site" |
| Bot row | REMOVE (needs a network call) |
| Connected "Today, 14:31" | `account.connected_at` formatted; hide the row when empty |
| "Messages sent this week" row | REMOVE (no honest count) |
| Send a test message | as 3.5; the "Planned" tag REMOVED |
| Use a different account | link `/onboarding/telegram`; the "Planned" tag REMOVED |
| "What Telegram does" list | fixed text, 5 items, all verified (table 4); times from `schedule` |
| "Notification settings" link | keep, to `/app/settings/notifications` |
| "Who can give commands" | `account.name` or "the connected account"; second line KEEP |
| Disconnect panel | confirm calls `POST /api/telegram/disconnect`; 200 -> disconnected state; 409 codes shown as: `owner_set_in_env` "The owner is set in your environment file. Remove it there.", `owner_set_in_config` "The owner is set in the configuration file.", `no_other_owner` "This is the only owner login, so it cannot be removed here.", `not_connected` "Telegram is already disconnected.", 403 local-only text; the Disconnect button is hidden when `can_disconnect=false` and the matching text is shown |
| disconnected state | `state == not_connected`: buttons "Connect Telegram" -> `/onboarding/telegram` |

### 3.7 Settings pages (all read-only)
All 7: remove the Review panel (`[data-review]`), the `set-foot` Cancel/"Review changes" buttons and the `data-field` edit logic; inputs become plain read-only text or `readonly`/`disabled` controls. Add one line per page: "To change this, use <link> or tell the agent on Telegram. Changes are confirmed on Telegram first." (links in the settings JSON `edit_url`). `result` paragraph REMOVE.
| Page | Blocks and source |
| --- | --- |
| business | Business name, email, phone, address, timezone, currency, signature = `settings/business`. "Business type" field REMOVE. Helper "Filled in from your Google account." REMOVE. AI line: "Every email says it was sent by an AI assistant on behalf of <name>. This line cannot be removed." KEEP |
| services | rows from `services[]` (name, `duration_min` min, price with `currency`); Add/Edit/Delete buttons REMOVE; "The agent quotes only from this list..." KEEP (rule 2); a link "Add or change a service" -> `/onboarding/services` |
| hours | 7 day rows from `days[]` (open times or "Closed"); "Slot length" reword "Default appointment length" = `appointment_minutes`; "Buffer between bookings" = `buffer_minutes`; "Shortest notice for a booking" REMOVE (no such setting) |
| automation | "Follow up after N days", "Most follow-ups N" (note text KEEP, rule 7), "Remind the customer N hours before the booking" = `reminder_hours_before`; "Limits you cannot change here": Emails per hour shows `email_rate_limit_per_hour`; AI disclosure and Prices rows KEEP. Add a read-only line for the schedule (daily summary hour, weekly report day and hour) |
| autonomy | three columns from the lists with the labels of table 4.2; ALL move buttons and per-item lock icons REMOVE; warning banner reworded (table 4); column footnotes KEEP |
| notifications | list of the 4 real items (Approval requests, Alerts, Daily summary at `daily_summary_hour`, Weekly report on <weekday> at <hour>), no switches; "Reminder before each booking" row REMOVE; "Daily summary time" editor REMOVE (show the hour as a fixed fact); the note "Alerts about failures stay on..." KEEP |
| telegram (settings) | badge and account from `settings/telegram`; the 3 owner-authorization items KEEP; "Use a different account" -> link `/onboarding/telegram` without the Planned tag; Manage Telegram link KEEP |

---

## (4) Copy-truth table

Decision key: KEEP = true as written; REWORD = say it truthfully (new text given); REMOVE = delete.

### 4.1 Claims checked against code
| # | Claim (page) | Code truth | Decision |
| --- | --- | --- | --- |
| 1 | "Checks Gmail every minute" (dashboard) | `tick_seconds()`: `TICK_SECONDS`, else `POLL_SECONDS`, default 60 | REWORD: "Checks Gmail every <N seconds or minute>." rendered from `summary.tick_seconds` (60 -> "minute"; multiples of 60 -> "N minutes"; else "N seconds") |
| 2 | "Pause stops everything it sends to customers. Messages to you still arrive." | True for sends (rule 12). But `poll_once` returns 0 while paused, so it also stops reading mail | REWORD: "Pause stops everything it sends to customers and stops it reading new email. Messages to you still arrive." |
| 3 | Paused banner "It sends no customer emails. You still get alerts on Telegram." | owner replies/alerts are not blocked by pause | REWORD: "The agent is paused. It sends no customer emails and reads no new email. You still get messages on Telegram." |
| 4 | "Last seen working 2 minutes ago" (dashboard, Gmail row) | No heartbeat exists | REWORD: "Last activity <time>" from `last_activity_at`; integrations: "Last worked <time>" |
| 5 | Badge "Running" | Only means "not paused"; the loop may not be running | KEEP label, but never describe it as live health; no "uptime" wording |
| 6 | "Messages sent this week 24" (telegram) | Owner rows all have `tool_called="owner.send"`; no counter | REMOVE |
| 7 | "Bot @AgentwareBot" (telegram) | Needs `getMe` network call | REMOVE |
| 8 | "Connected Today, 14:31" | `tg_owner.connected_at` exists for web-bound owners only | REWORD: show `account.connected_at`; hide when empty |
| 9 | "Last message today at 14:05" | `store.last_owner_message_at()` is real | KEEP (rendered from data) |
| 10 | Weekly report in "Daily summary and weekly report" (telegram, notifications, sample) | `weekly_report` job is real: Monday 08:00 default (`REPORT_WEEKDAY`, `REPORT_HOUR`); daily at `SUMMARY_HOUR` default 18 | KEEP; show the real day/hour from `schedule` |
| 11 | Notification switches (6) and "Daily summary time" input | No config backs them; jobs always run | REMOVE (fixed facts only) |
| 12 | "Reminder before each booking: a copy of each customer reminder" to owner | No code sends an owner copy of reminders | REMOVE |
| 13 | Notifications "Alerts: Failures, complaints, refunds and flagged emails" | `ctx.alert` on failures; complaint/refund held with approval card | KEEP |
| 14 | "Export log" button | `/api/app/activity.csv` | KEEP, wired (redacted, formula-safe) |
| 15 | "Show older entries" | `before` paging | KEEP, wired |
| 16 | "1 action failed today. The agent told you on Telegram and sent nothing half-done." | Retry once, then log and alert (rule 11), but not every failure produces an alert | REWORD: "N action(s) failed today. Open the rows marked Failed to see why." |
| 17 | `Planned` tags (telegram page, settings-telegram) | Test message route exists; relink flow exists at `/onboarding/telegram` | REMOVE both tags (both buttons now work). No `Planned` tag may remain on any page |
| 18 | "Use a different account" | Relink via onboarding is real (new link + web Yes) | KEEP, link `/onboarding/telegram` |
| 19 | Dashboard "Open Telegram", "Calendar", "Open Gmail"; integrations bottom links | No URL available without external links | REMOVE |
| 20 | "Rule changes need your confirmation on Telegram. Email text can never change these rules." (autonomy) | `autonomy` is a PROTECTED path: no draft can change it; there is no Telegram route for it | REWORD: "These rules are fixed. They are not changed from this site, from Telegram or from an email." |
| 21 | Autonomy move buttons and per-item locks | Autonomy is not editable | REMOVE |
| 22 | "Business type" input | No such config field | REMOVE |
| 23 | "Filled in from your Google account." (business email) | Email comes from the config file | REMOVE |
| 24 | "Shortest notice for a booking / The agent offers no slots sooner than this." | No such setting | REMOVE |
| 25 | "Slot length" | `appointment_minutes` is the default length for a service with no duration | REWORD: "Default appointment length" |
| 26 | Settings Review/Cancel panel and "Sample only" toasts | Settings are read-only | REMOVE |
| 27 | "Only X's Telegram account can give commands." / "Messages from any other account are ignored and written to the activity log." | `is_owner` check + `ignored` audit (`non_owner_command`) | KEEP |
| 28 | "Change the owner account: needs a new link made on this site, then your confirmation" | Link flow + web Yes (m6-onboarding-live) | KEEP |
| 29 | "Rule and price changes: only after you confirm a readable draft" | Rule 14 | KEEP |
| 30 | "Without Telegram ... alerts show only here/on this site." | App pages show no queued owner messages (queue is delivered on reconnect) | REWORD: "Without Telegram the agent cannot message you. Requests wait on the Approvals page. Messages for you are held and delivered when Telegram is connected again." |
| 31 | Approvals "You also get each request on Telegram. Answer in either place." | True when connected; decide reuses the Telegram path | KEEP, show only when `telegram.connected`; otherwise "Connect Telegram to also get requests there." |
| 32 | Approvals "What the customer wrote" quote | Body not stored on the approval | REMOVE quote; show subject and sender |
| 33 | "With 20% off ₦16,000" | Agent never invents a discount (rule 2) | REMOVE |
| 34 | Approve effect lines ("Confirms the booking at ₦16,000", "Sends a short holding reply") | Real effects: `approvals._execute` (books, reschedules, or "Marked handled. Nothing was sent."); holding reply is sent at creation, not on approve | REWORD with `approve_effect` / `reject_effect` sentences (3.4) |
| 35 | "Answering here or on Telegram closes the request in both places." | `decide_approval` is the single source of truth; stale decide answers "already" | KEEP |
| 36 | History "Last 30 days" and "Rejected on Telegram/this page" | Derived rule in 1.4 | KEEP; omit the channel when unknown; "this page" becomes "this site" |
| 37 | Integrations "Reads customer email and sends replies, each marked as sent by an AI assistant." / "Checks free slots and adds bookings." / "Saves quotes and invoice details to your sheet." | Matches rule 8 and the Calendar/Sheets tools | KEEP |
| 38 | Integrations note "Nothing the agent does needs more access than this page shows." | Scopes: gmail.modify, calendar, sheets, docs (docs not listed) | REWORD: "You allow each Google service on Google's own screen. The agent never deletes email." |
| 39 | "Check all connections" | No live probe | REWORD as in 3.5 toast |
| 40 | Hero text "Telegram: ... pause and resume all happen here." | Telegram `pause`/`resume` exist | KEEP |
| 41 | Services page "The agent quotes only from this list. It never invents a price or a discount." | Rule 2 | KEEP |
| 42 | Automation "Two is the most. The agent stops at once if the customer says no." | `max_follow_ups le=2`; `client_said_no` stops | KEEP |
| 43 | Automation locks: "Emails per hour", "AI disclosure", "Prices" | PROTECTED fields | KEEP; show the number for emails per hour |
| 44 | `<meta description>`: "design sample data only" | Pages are live | REWORD on all 12: "Back-Office Agent app." |
| 45 | Sidebar "Glow Studio Lagos", "Africa/Lagos", dates, names (Ngozi, Kemi, Tunde, Adaeze, Amara) | Sample | REMOVE (data fills them); no sample name may remain in any HTML |
| 46 | Activity empty text "Send a test booking email to your business address to see the agent work." | True | KEEP |

### 4.2 Autonomy labels (per key, no merged rows)
`booking` Bookings; `reschedule` Reschedules; `cancel` Cancellations; `standard_quote` Standard quotes; `logging` Logging; `reminder` Reminders; `follow_up` Follow-ups; `label` Labels; `answer_question` Answers to questions; `discount` Discounts; `unknown_item` Unknown items; `refund` Refunds; `complaint` Complaints; `outside_rules` Anything outside the rules; `delete_email` Delete email; `spend_money` Spend money; `change_rules_from_email` Change rules from an email. The merged sample row "Reschedule and cancel" is gone.

---

## (5) How decide reuses `handle_owner_message`

- Entry: `core.owner_commands.handle_owner_message(OwnerInbound, tools)`; the route builds the same typed command the Telegram buttons produce (`"<id> 1|2|3 [text]"`), so `_APPROVAL` matches and `decide()` runs the identical `apply()` code (`execute_approval`, `reject_approval`, `owner_mail.execute`, `st.decide_approval`).
- `OwnerInbound` fields: `message_id="web:<uuid4 hex>"` (unique, so the replay guard never swallows it), `from_number=<owner key>` (1.10 step 2), `body=<command>`, `media=[]`, `received_at=tools.clock.now()`, `replied_to_sid=""`.
- Owner id key: Telegram channel `telegram:<cfg.trust.owner_telegram_id>`; if unbound `telegram:web`; Twilio channel `cfg.trust.owner_whatsapp`; else `whatsapp:web`. The handler never checks it; the web session is the authority (documented exception to rule 9, owner-approved in the lead plan).
- Audit key for the handler's rows: `telegram:web:<hex>` or `whatsapp:web:<hex>`. The 2.2 source rule turns that into `web`. The handler's rows are `owner_approve:<outcome>`, `owner_edit:<outcome>`, `owner_rejected`, `owner_rejected:failed`, `owner_stale_id`, with `result` `approval <id>: ...`.
- Detect before calling (no handler call, no Telegram noise): missing -> 404; `config_draft` -> 409 `use_telegram`; `decision != "pending"` -> 409 `already_decided`; `owner_task` + edit -> 409 `edit_not_supported`; paused + approve/edit -> 409 `paused`; blank edit text -> 422 (otherwise, with `tg=True`, the handler would only set the Telegram focus and ask the owner on Telegram).
- Detect after calling: re-read the approval; if still pending read the last audit row of the iid (`...:paused`, `owner_stale_id`, `...:failed`).
- Reply behaviour from the web: the handler's `_say` posts "#id approved / reply sent / rejected / not done" to the owner's Telegram (or queues it). If the item was the Telegram focus the next card is pushed. Old Telegram buttons on this card then answer "already <decision>". The web does not suppress, edit or delete those messages.
- Concurrency: the handler holds one process lock, so a web and a Telegram decision at once serialise; the loser gets `already_decided`.
- The edit text is the owner's own words; it passes `render_owner_reply_email` + `self_check` like on Telegram. Text inside the customer's email is never used as a command (rule 3).

---

## (6) File split (no file is edited by two runs)

| Run | Owner | Files |
| --- | --- | --- |
| A | runtime-builder | `src/backoffice/app.py`, `src/backoffice/monitor/views.py` (new) |
| B | runtime-builder (parallel, different files) | `src/backoffice/monitor/web/app/*.html` (12), `src/backoffice/monitor/web/app/app.js`, `src/backoffice/monitor/web/app/app.css`, `src/backoffice/monitor/web/onboarding/review.html` |
| tester | tester | `tests/test_app_live.py` (new); updates listed in (9) |
| docs-writer | docs-writer | `TODO.md` sections 4 and 10.3 |
Nobody touches `core/`, `channels/`, `tools/`, `contracts/`, `store/`. No integrations-builder work is required.

### Run A (app.py + views.py)
`app.py`:
1. `NEXT_ALLOWED` = old three entries + `"/app"` + every `/app/<slug>` (from `APP_SLUGS`) + every `/app/settings/<section>` (from `APP_SETTINGS`). Build it from the tuples (defined above `NEXT_ALLOWED`, or compute after). `_safe_next` DEFAULT STAYS `"/monitor"` (it redirects signed-in browsers to the dashboard, step 3); this keeps `/auth/login` behaviour and its tests.
2. New `require_app_page_session` (replaces the unauthenticated app routes): `_authorize(request, f"/signin?next={path}")` where `path` is the request path only if it is in `NEXT_ALLOWED`, else `/signin?next=/app/dashboard`. Attach to `/app`, `/app/{slug}`, `/app/settings/{section}`. 404 for unknown slugs stays. Update the comment "public static pages".
3. `/monitor`: signed-in browser (cookie valid via `_valid_session`, no `Authorization` header, `Accept` contains `text/html`) -> 303 `/app/dashboard`. Bearer/Basic or non-HTML callers keep the existing 200 HTML. Unsigned browsers keep 303 `/signin`. `/audit`, `/pause`, `/resume` unchanged. Also change the `_switch` HTML redirect target `/monitor` (kept; it redirects).
4. New helper `_telegram_block(tools)` (1.1) built on `_telegram`, `_link_view`, `_env_owner_id`, `LinkStore.stored_owner_id`.
5. New routes (all `include_in_schema=False`): `GET /api/app/summary`, `/api/app/activity`, `/api/app/activity.csv`, `/api/app/approvals`, `/api/app/integrations`, `/api/app/settings/{section}`; `POST /api/app/pause`, `/api/app/resume`, `/api/app/approvals/{approval_id}/decide`; `POST /api/telegram/disconnect`. Read routes are plain `def` (threadpool). Wrap each in the common 500 handler. `activity.csv` is registered before any `{...}` route that could shadow it.
6. Decide route per 1.10; `_audit_web` for `web_pause`, `web_resume`, `web_decision`, `telegram_disconnected`, `telegram_disconnect_rejected`.
`monitor/views.py` (pure, no FastAPI import; takes `Toolbox` and the telegram dict):
`derive_rows(rows) -> list[ActivityRow]` (table 2, one pass, tool_error recovery check), `build_summary(tools, telegram)`, `build_activity(tools, filter, q, before, limit)`, `activity_csv(tools, filter, q)`, `build_approvals(tools, status)`, `build_integrations(tools, telegram, can_connect_here)`, `build_settings(tools, section, telegram)`, `schedule_info()`, `tick_seconds` import from `scheduler.poll`. Read the audit rows once per request. The old inline `monitor()` HTML stays in `app.py` unchanged.

### Run B (static files)
- Convert the hard-coded rows and numbers to `<template>` markup or empty containers; `app.js` gets the data layer (3.1), per-page modules, and removes the sample handlers (`SAMPLE_*`, in-page pause, settings review, services/autonomy modules).
- 12 pages: apply 3.1 to all; 3.2 to 3.7 per page; the copy table 4 exactly.
- `onboarding/review.html` line 63: `<a id="rv-monitor" href="/app/dashboard" hidden>Open the dashboard</a>`. The element id `rv-monitor` stays, so `onboarding.js` is untouched.
- Do NOT edit `index.html` (its `/monitor` nav link keeps working through the redirect), `signin.html`, `onboarding.js`, `styles.css`. New CSS goes in `app.css`.
- Requests: every POST sends `Content-Type: application/json` and a JSON body (`{}` when empty), `credentials` same-origin. A 403 with `local requests only` shows "Do this on the computer that runs the agent." A 409/422 shows its `message`.
- Contract between A and B is this plan's JSON only. B may stub responses locally; stubs are not committed under `monitor/web/`.

---

## (7) Acceptance criteria (tester; real functions or TestClient, mocked tools, no live APIs)

Guards and routing
1. Without a session: `GET /app`, each of the 5 `/app/<slug>` and 7 `/app/settings/<section>` -> 303 to `/signin?next=<that path>` for `Accept: text/html`; 401 for other callers. With a session: 200 HTML.
2. `/signin?next=/app/dashboard` reflects the value; `/signin?next=/app/evil`, `https://x`, `//x` reflect nothing. `/auth/login` with `next=/app/activity` redirects there; with no/invalid next redirects to `/monitor`.
3. `/monitor`: signed-in browser (cookie, `Accept: text/html`) -> 303 `/app/dashboard`; Bearer and Basic callers -> 200 HTML unchanged; unsigned browser -> 303 `/signin`; token unset -> 503.
4. `/audit`, `/pause`, `/resume` behave exactly as before (auth, CSRF, redirect for HTML).
5. Every new `/api/app/*` GET and POST and `/api/telegram/disconnect`: no auth -> 401; `MONITOR_TOKEN` unset -> 503; Bearer works.
6. Every new POST: cross-site (`Sec-Fetch-Site: cross-site` or foreign `Origin`) -> 403 and nothing changes; `Content-Type` not JSON -> 415; body over 64 KB -> 413; body `not json` -> 422 `invalid`.
7. Every `/api/app/*` response has `Cache-Control: no-store`.
8. A store call that raises inside a view -> 500 `{"error":"failed"}` with no exception text.
9. Unknown settings section -> 404 `not_found`. `PUT`/`POST` on any settings route -> 405.

Summary
10. Empty store: all counts 0, `needs_you=[]`, `recent=[]`, `upcoming=[]`, `last_activity_at=null`, `paused=false`.
11. Seeded store: `handled_today` counts distinct inputs with an `outcome:*` row today; yesterday's rows are excluded (clock-controlled, local timezone midnight).
12. `bookings_today` counts only `tool_call store.add_booking` rows today. `failed_today` equals the number of rows with outcome Failed today.
13. `waiting` counts pending `action` + `owner_task` only; a pending `config_draft` increments `settings_drafts_waiting` and not `waiting`.
14. `upcoming` lists at most 3 confirmed future bookings, ascending; cancelled and past ones are excluded.
15. `recent` has at most 5 rows, none `Logged`, newest first.
16. `paused` flips after `POST /api/app/pause` and after Telegram `pause` text through `handle_owner_message` (same flag).
17. `tick_seconds` follows `TICK_SECONDS`, then `POLL_SECONDS`, default 60. `schedule` defaults are 18, Monday (0), 8 and env overrides clamp as in `jobs.py`.
18. Telegram block: not Telegram channel -> `enabled=false, connected=false`; env owner id -> `managed_in="env"`, `can_disconnect=false`; web-bound owner -> `managed_in="web"`, `can_disconnect=true` only if `owner_whatsapp` is set.
18b. Link in state `confirm` with a stranger candidate: `telegram.account` is still the bound owner (or null) and never the candidate; link in `waiting` with a bound owner: `connected` stays true and no "not connected" banner data appears.
18c. Activity rows written by `web_pause`, `web_resume`, `web_decision` and `telegram_disconnected` show their own `input` text (for example "pause from this site"), never "telegram link".
19. No response contains a bot token, link token, link code, `MONITOR_TOKEN`, Google token text or any `.env` value (assert on a fixture with distinctive secrets).

Outcome derivation
20. One parametrised test per row of table 2.1 (decision, tool, result -> outcome, source, title), including `owner_rejected:7` (Logged) vs `owner_rejected:failed` (Failed).
21. `tool_error` with a later `tool_call` of the same tool in the same input -> Logged; `tool_error` with no later success -> Failed.
22. Unknown decision `weird_new_thing` -> Logged, title `Weird new thing`.
23. Source: `input_id` `web-onboarding_section_staged-...` and `telegram:web:abc` -> `web`; `input` starting `email from` -> `email`; `scheduler from` -> `scheduler`; `tool_output from` (no web id) -> `system`.
24. `job_daily_summary` + `owner.send` + `sent: 40 chars` -> Acted; `failed: X` -> Failed; empty `tool_called` -> Logged.

Activity
25. `filter=acted|asked|paused|failed|flagged|all` each return only matching rows; `flagged` uses the flag set in 1.2 (e.g. `injection_attempt` yes, `unknown_item` no).
26. `q` matches case-insensitively over input/decision/tool/result/reason/title; `q` longer than 100 -> 422.
27. Paging: 120 rows, `limit=50` -> 50 rows, `next` = id of the last; following with `before=next` gives the next 50 then 20 with `next=null`; no overlap, newest first; `total` is the same on every page.
28. Bad `filter`, `limit=0`, `limit=101`, `before=abc` -> 422 `invalid` with `fields`.
29. Stored text is returned as stored (a row with `<script>` keeps the characters, JSON-escaped); a row with a secret shows the redacted form only.
30. CSV: header row exact; `Content-Type text/csv`; `Content-Disposition` attachment; a cell starting `=cmd`, `+1`, `-1`, `@x` is prefixed with `'`; commas/quotes/newlines are quoted per RFC 4180; no `input_id` column; capped at 5000 rows; same filter/q as the JSON.

Approvals
31. `status=pending` lists pending approvals oldest first with the whitelisted fields only (no raw `payload`, no `message_id`, no `thread_id`); `list_price` equals the config price for a known service; unknown service -> `service_known=false`, `list_price=null`.
32. `config_draft` item: `can_decide=false`, `decide_via="telegram"`, no customer/request details.
33. `status=history` returns only non-pending approvals from the last 30 days; `decided_via` is `web` for a web decision, `telegram` for a Telegram decision, `""` when no audit row matches.
34. Invalid `status` -> 422.

Decide
35. Approve a pending `confirm_booking` action via web with a fake Gmail/Calendar: approval becomes `approved`, one booking and one confirmation email exist (same effects as the Telegram `1` command: compare against a parallel run through `handle_owner_message`); response 200 `{"ok":true,"decision":"approved"}`.
36. Edit with text: approval `edited`, the owner-written reply is emailed to the stored sender (not to anyone named in the text), AI disclosure present. Edit with blank/whitespace text -> 422 and nothing is sent; text over 1000 chars -> 422.
37. Reject (no picked slot): approval `rejected`, nothing sent. Reject with `picked_slot`: customer gets the "time not available" email.
38. Second decision on the same id (web then web, web then Telegram text, Telegram then web) -> web returns 409 `already_decided` with the current decision; the handler is NOT called for the pre-check case (no new `owner_*` audit row from web, no extra Telegram message).
39. Config draft id -> 409 `use_telegram`; the approval and config are unchanged (rule 14).
40. Paused: approve/edit of an approval whose effect sends something -> 409 `paused`, approval still pending, no email, no handler call; resume then approve works. Reject while paused is allowed; approve of a `marks_handled` approval while paused is allowed (same as Telegram).
41. Unknown id -> 404; non-int id -> 404; `owner_task` + edit -> 409 `edit_not_supported`; bad choice -> 422.
42. Failure inside the action (Calendar raises): 409 `not_done` with a short redacted message; approval still pending; nothing half-sent.
43. Slot taken meanwhile: customer is offered new times, approval closed, response 200 with the "time was taken" message.
44. Audit: every decide writes a `web_decision` row (no edit text in it) with source `web` and the handler's `owner_*` rows share the `...:web:<hex>` key; the Telegram owner receives the confirmation text through the fake owner channel.
45. Decide uses `message_id` starting `web:` and a `from_number` of `telegram:<id>` (Telegram channel) or the owner WhatsApp (Twilio); an email body cannot choose an id, owner or recipient.
46. Race: two concurrent decisions on one id produce exactly one action and one 409.

Pause / resume
47. `POST /api/app/pause` -> 200 `{"paused":true}` and an audit row `web_pause`; a second pause is 200; resume -> `{"paused":false}` and `web_resume`. While paused, a customer-facing send through the guarded tools is blocked (rule 12) and the poll reads no mail.

Integrations and Telegram
48. Google states: no token file -> all three `disconnected`; token with base scopes only -> gmail/calendar `connected`, sheets `needs_attention`; all scopes -> `connected`; a newer `tool_error gmail.*` than last `tool_call gmail.*` -> gmail `needs_attention`.
49. `can_connect_here` is true for a local request and false when `X-Forwarded-For` is present.
50. `POST /api/telegram/disconnect`: web-bound owner + `owner_whatsapp` set -> 200 `not_connected`, kv `tg_owner` cleared, `tools.config.trust.owner_telegram_id` and the channel's id both None, `is_owner("telegram:<old id>")` false, audit `telegram_disconnected`; env id set -> 409 `owner_set_in_env`; no owner -> 409 `not_connected`; yaml-set owner -> 409 `owner_set_in_config`; no `owner_whatsapp` -> 409 `no_other_owner`; Twilio channel -> 409 `not_enabled`; non-local request -> 403; cross-site -> 403.
51. After disconnect a stranger's `/start <valid code>` is still only recorded as a candidate (rule 9) and a pending owner message is queued, not dropped.

Settings
52. Each section returns the live config values; after an approved draft changes a price, `settings/services` shows the new price without restart.
53. `settings/autonomy` lists the 17 keys with the table 4.2 labels in config order; `settings/hours` returns 7 days Mon..Sun with a closed day as `open:false`.
54. `settings/business` and `settings/telegram` contain no secret, no token, no code.

Static pages (HTML/JS checks)
55. None of the 12 pages contains `Design sample data`, `sample only`, `Planned`, `Ngozi`, `Kemi`, `Tunde`, `Adaeze`, `Amara`, `Glow Studio`, `AgentwareBot`, `Messages sent this week`, `Show older` with `data-todo`, or any `data-todo` attribute.
56. `app.js` has no `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `localStorage`, `sessionStorage`, `http://` or `https://` URL; all `fetch` URLs start with `/api/` or `/auth/`.
57. Copy truth: the dashboard shows no "every minute" literal (built from `tick_seconds`); no page contains "Last seen working", "Reminder before each booking", "Shortest notice", "Business type", "Filled in from your Google account".
58. Settings pages contain no `data-review`, no `data-rev-confirm`, no `data-move`, no Add/Delete service buttons.
59. `review.html` finish link points to `/app/dashboard`; element id `rv-monitor` still exists.
60. Every page keeps the skip link, the `aria-live` region and the state containers (`loading`, `empty`, `error`, `paused`, `disconnected`, `lost`).
61. Whole suite green (baseline 1405 plus the new tests, minus the tests rewritten in (9)).

---

## (8) Edge cases (builders read)
- Empty config or store: every builder returns empty lists, never raises.
- `audit_rows()` returns every row: compute once per request; CSV capped at 5000.
- Naive datetimes from the Store: treat as UTC before comparing or formatting.
- A sender string, subject, reason or result may contain markup or very long text: return as stored (already redacted, bounded at 300/1000); the page uses `textContent`.
- The approval list can contain an approval whose `payload` lacks keys: use `.get`, never raise.
- Demo mode: audit times and "today" follow the demo clock; the page shows `summary.demo.enabled` in a small note "Demo mode: 1 day = N min" next to the timezone (reuse the existing `_demo_badge` facts).
- A web decide must never be possible for a config draft, even if a stale page sends it.
- Disconnect is refused whenever it could leave the install with no owner identity.
- Over ngrok (non-local) the local-only actions answer 403; the UI shows the "computer that runs the agent" text.

## (9) Existing tests that this change breaks (tester updates, do not delete coverage)
- `tests/test_app_pages.py`: app routes now need a session; the `?state=` preview and sample-data assertions go; the "public static pages" tests become session tests.
- `tests/test_local_auth.py`: lines about `/monitor` with a cookie (about 197-203, 258, 693-699) now expect 303 to `/app/dashboard` for a signed-in HTML browser; Bearer cases stay 200. The `next` whitelist tests (230-233, 647) add the `/app/*` values; the default stays `/monitor`.
- `tests/test_onboarding_pages.py` (about 211, 369-372): finish link `/monitor` -> `/app/dashboard`.
- `tests/test_landing.py`: nav `/monitor` link is unchanged (redirect), so only the signed-in expectations change.
- `tests/test_m2_monitor_auth.py`, `tests/test_m4_app.py`: use Bearer, expected unchanged.

## (10) Deviation and open questions (lead decides; plan assumes the first option)
1. DEVIATION from the approved lead plan: the lead plan says the default post-login target becomes `/app/dashboard`. This plan keeps `_safe_next` default `/monitor` (which 303-redirects a signed-in browser to `/app/dashboard`), so the user lands on the same page and no `/auth/login` test is rewritten. Alternative: change the default; needs `tests/test_local_auth.py` 83/233/647 and `test_onboarding_live.py` 1129 rewritten. Default post-login target: keep `/monitor` (redirects to the dashboard, no test churn) versus change `_safe_next` default to `/app/dashboard` (needs `tests/test_local_auth.py` 83/233/647 and `test_onboarding_live.py` 1129 rewritten). Assumed: keep.
2. Should a web Pause/Resume also send the owner a Telegram line ("paused from the web")? Assumed: no (audit only).
3. "Running" badge means "not paused" only. Accept, or add a heartbeat (needs a core/scheduler change, out of scope)? Assumed: accept.
4. Web decide while Telegram is disconnected: the handler's confirmation message queues for the owner. Assumed: acceptable.
