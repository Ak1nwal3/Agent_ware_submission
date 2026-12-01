# Plan: m6-google-link (change business email, disconnect Google, per-service switches)

Approved design: `/home/rbj/.claude/plans/radiant-skipping-newt-of-faa9d95e-0f7b-4276-b028-6c98733eb038.md` (sections A to E). Follow it. Where this plan is stricter or different, this plan wins; the differences are in "Deviations from the lead plan" at the end.
Builds on: `docs/plans/m6-app-live.md` (JSON style, `_err`, `_audit_web`, `_view_guard`, `views.py`), `docs/plans/m6-local-auth.md` (local session guard).

## Contract changes
Applied now: a comment-only change in `src/backoffice/contracts/db.py` (reserved kv keys). No code, no model, no signature changed.

Both changes below are APPROVED by the owner and APPLIED in `contracts/tools.py` (reason: str, known codes in a comment) and `contracts/db.py` (`Store.clear_sheets_refs`). Builders may now call `store.clear_sheets_refs()` directly; the `getattr` fallback is no longer required but harmless.

Owner decisions: stale approvals stay visible; Reject works; Approve is refused with a clear message (not hidden). Builder order: integrations-builder + runtime-builder in parallel, then core-builder.

1. [APPROVED] `contracts/tools.py` `ActionBlocked.__init__(reason: Literal["paused","rate_limited","no_disclosure"])` and its docstring. Runtime accepts any string, so nothing breaks, but the annotation would lie. Proposed: `reason: str`, docstring "one of paused, rate_limited, no_disclosure, not_connected, or service_off:<gmail|calendar|sheets|docs>". Builders must NOT edit it; they pass plain strings.
2. [APPROVED] `contracts/db.py` `Store` Protocol: add `def clear_sheets_refs(self) -> int: ...` ("blank `sheets_row` on every client, quote and document; returns rows changed"). Reason: `SqliteStore.upsert_client` refuses to blank `sheets_row` (`store/sqlite.py` lines 169-170, "blank incoming fields must not wipe stored values"), so after an account change old row numbers would be written into the NEW spreadsheet and overwrite other clients' rows. Without owner OK the runtime-builder still adds the method to the concrete `SqliteStore` (no contract file touched) and callers use `getattr(store, "clear_sheets_refs", None)`; a store without it is skipped and a warning `sheets_refs_not_cleared` is added to the change notice.

## Goal
1. The signed-in owner sees which Google address the agent uses ("Connected as ...") and can change it in one flow on the computer that runs the agent.
2. The owner can disconnect Google (revoke at Google + delete the local token).
3. The owner can switch Gmail, Calendar, Sheets, Docs off and on individually; a switched-off service is blocked in the tool wrapper, not only in the UI.
4. Reconnect really repairs a revoked or expired grant.
5. The mailbox-bound state (cached address, Sheets and Docs ids, row refs, stale approvals, old threads) is handled on every account change, with no restart.

Out of scope: several Google accounts at once, per-scope revoke (Google has none), deleting Google data, dynamic "your contact email differs" inline note on the Profile page (static helper text only), auto-editing `trust.owner_email_domains` (rule 14: config only via the owner's confirmed draft).

## Safety rules in play
3 (addresses and ids shown as text only, `textContent`), 4 (disconnect and account change never delete email or Google data), 9/10 (every route local-only + session + same-origin, every change audited), 11 (a blocked or failed call never half-sends; the item is held, never lost), 12 (pause untouched and checked first), 13 (token read only inside `google_auth`, sent only in the body of the revoke request, never logged, audited, returned, put in a URL or in an exception message), 14 (config is not written by these routes).

## Verified facts (code read)
- `tools/google_auth.get_credentials()` falls into `InstalledAppFlow.run_local_server` (a browser consent, blocking) whenever the token is missing or has no refresh token. `GmailClient()`, `GoogleCalendarClient()`, `GoogleSheetsClient()`, `GoogleDocsClient()` all call it in their constructors. Therefore NO real client may be constructed without a valid saved token, in any web request thread.
- `google_auth_oauthlib` installed (`.venv/lib/python3.12/site-packages/google_auth_oauthlib/flow.py`): `InstalledAppFlow.run_local_server(..., timeout_seconds=None, **kwargs)` (line 375-387) passes `**kwargs` to `self.authorization_url(**kwargs)` (line 456), which forwards them to `oauth2session.authorization_url(auth_uri, **kwargs)` (line 258-260). `access_type="offline"` is set by default (line 243). So `run_local_server(port=0, timeout_seconds=300, prompt="select_account consent")` does reach Google as `prompt=select_account consent` and still yields a refresh token.
- `app.py` builds one `Toolbox` (`_tools`); `main()` passes the SAME object to `run_loop`. `Toolbox` is a plain `@dataclass` (mutable). Calling `build_toolbox()` again would rebind the global and build a new owner channel, LLM and clock that the scheduler never sees. The live rebuild must mutate the existing guard objects in place.
- `tools/pause_guard.py` wrappers hold the real client in `_i`; `tests/fakes.py` builds `GuardedMail/Calendar/Sheets/Docs(fake, real SqliteStore)`.
- `scheduler/poll.poll_once` calls `tools.gmail.list_unread(20)` with no local catch; `run_tick` logs an exception per tick. `_done()` retries a mail only when its last final outcome row is `outcome:paused`; `outcome:failed` counts as done and is never retried.
- `core/act.py` and friends treat only `b.reason == "paused"` as "hold and retry"; any other `ActionBlocked` becomes `failed` plus an owner alert with the raw reason text. `core/pipeline.process_input` turns an uncaught exception into `outcome:failed`. `choose_slot`, `render_offer_question`, `render_time_question` call `calendar.is_free/find_free_slots` with no local catch (`pipeline.py` lines 109, 113; `records.py` lines 294-298, 386; `approvals._execute` line 76).
- `proactive.py` line 191-195: any non-paused `ActionBlocked` on a customer send alerts the owner and calls `mark_blocked` (the reminder or chase is dropped).
- `core/records._sheet` alerts the owner on every failed Sheets row. `core/owner_intent._write` returns `b.reason` raw into the owner message. `core/owner_commands.decide` keeps an approval pending when `execute_approval` returns `failed`/`paused`, and records `approved` only on `acted`/`clarified`. The web decide route reaches the same `execute_approval`.
- `Store.kv` keys used today by mailbox-bound code: `sheets_id`, `sheets_url`, `sheets_told` (`tools/sheets.py`, `core/records.py`), `notes_doc_id`, `research_doc_id` (`core/owner_intent._DOCS`). Env overrides: `SHEETS_ID`, `NOTES_DOC_ID`, `RESEARCH_DOC_ID`, `GOOGLE_CALENDAR_ID` (`tools/calendar.py` line 27).
- `core/decide.py:119` uses `cfg.trust.owner_email_domains` + `known_contacts` only for lookalike detection. Nothing in `core/` or `tools/` assumes a fixed own address except `GmailClient._me` (cached on first use).
- Existing tests: `tests/test_local_auth.py` monkeypatches `google_auth.connect_in_background` with a ZERO-argument fake and asserts `calls == [1]` for a POST with no body, with `Accept: text/html`, and with JSON headers; it also runs `_run_connect` with a patched `get_credentials(..., timeout_seconds=...)` and expects `seen == [300, 300]`. `tests/test_app_live.py` line 1794-1795 asserts every `summary.connections.*` value and `google.gmail|calendar|sheets` has EXACTLY the keys `{state, last_ok_at, last_error_at}`.

---

## (1) `tools/google_auth.py` seam (integrations-builder; both builders code against this)

All new functions return fixed messages only (no paths, tokens, exception text). Existing names, signatures and fixed messages stay.

```
PROMPT_RECONNECT = "consent"
PROMPT_CHANGE    = "select_account consent"

get_credentials(scopes=None, timeout_seconds=None, prompt=None)
```
- `prompt=None`: today's behaviour exactly (a patched `get_credentials(timeout_seconds=...)` in tests must still work: the plain connect path must NOT pass a `prompt` keyword at all).
- `prompt` set: the saved token is IGNORED (not read, not deleted). Build the flow, call `flow.run_local_server(port=0, prompt=prompt, **timeout_kwargs)`. The token file is written ONLY if the returned credentials carry all four scopes in `SCOPES`; otherwise raise `ValueError("partial")` (not written, existing token untouched) and `_run_connect` shows `_MSG_PARTIAL`.
- Thread-local switch `no_consent()` (context manager): inside it `get_credentials` never opens a flow. It raises `ConsentNeeded(RuntimeError)` instead of `run_local_server`. Used by `factory.rebuild_google`.

```
set_on_connected(fn: Callable[[str], None] | None) -> None   # module-level hook, default None
connect_in_background() -> dict            # UNCHANGED signature and behaviour (plain "Connect Google")
reconnect_in_background() -> dict          # new: forced re-consent, prompt "consent"
change_account_in_background() -> dict     # new: revoke + delete, then consent with prompt "select_account consent"
disconnect() -> dict                       # new
connect_status() -> dict                   # unchanged shape {state, message}
```
- `_run_connect(prompt=None, kind="connect")`: after `get_credentials` succeeds and `is_connected()` is true: if a hook is set, set state `running` with message "Finishing setup." and call `hook(kind)` (kind is `"connect" | "reconnect" | "change"`) inside try/except (log the exception TYPE only); THEN set state `connected`. So the page never sees "connected" before the toolbox is rebuilt. With no hook the behaviour is identical to today (existing tests unchanged).
- `reconnect_in_background()`: same guards as `connect_in_background` (running -> return the snapshot, no second flow; missing credentials file or `GOOGLE_TOKEN_FILE` -> same error states). It does NOT check `is_connected()` (that is the defect) and does NOT delete the saved token. Starts the thread with `prompt=PROMPT_RECONNECT, kind="reconnect"`. A cancelled or failed consent leaves the old token and the old state untouched.
- `change_account_in_background()`: under `_lock`: if running -> return the snapshot; precheck credentials file and `GOOGLE_TOKEN_FILE` (error states as today, BEFORE anything is revoked); set state `running` with message "Removing the old Google sign-in."; release the lock; call `_revoke_and_delete()` (section 6; may take up to 10 s, so it is outside the lock); then start the thread with `prompt=PROMPT_CHANGE, kind="change"`. Returns `{**snapshot, "revoked": bool}`. If no token file exists it skips the revoke (`revoked: False`) and just starts the consent. If the token file cannot be removed or blanked: state `error`, message `_MSG_NOT_REMOVED`, no consent started.
- `disconnect()`: if state `running` -> return `{"state": "running", "revoked": False}` unchanged (route maps it to 409). Else `_revoke_and_delete()`; set `_state` to idle; return `{"state": "disconnected", "revoked": bool}`.
- Fixed messages added: `_MSG_NOT_REMOVED = "Could not remove the saved Google sign-in. Delete the token file by hand and try again."`

## (2) `tools/` wrappers and factory (integrations-builder)

### 2.1 `tools/gmail.py`
Add public `GmailClient.account_address() -> str` (lowercased `getProfile(...).emailAddress`, uses the existing `_my_address()` cache). Nothing else changes; a rebuilt `GmailClient` has a fresh `_me`, so the loop guard (`list_unread` skipping our own mail, `get_thread` `from_me`) uses the NEW address after a change.

### 2.2 `tools/pause_guard.py`: the single choke point
Add `ActionBlocked("service_off:<name>")`, `<name>` in `gmail | calendar | sheets | docs`.

```
class _Paused:
    _svc_name = ""                  # set by each wrapper
    def _svc(self):                 # raises ActionBlocked(f"service_off:{name}") when kv svc_off:<name> == "1"
    def swap_inner(self, inner): self._i = inner
    def mark_offline(self): self._i = OfflineClient()
class OfflineClient:                # every attribute is a function that raises ActionBlocked("not_connected")
```
- The switch test is exactly `store.kv_get("svc_off:<name>") == "1"`. Any other value (None, "", "0") means ON. If the store has no `kv_get` attribute (minimal test fakes) the service counts as ON. An exception from `kv_get` propagates like one from `is_paused()`.
- Order for WRITE methods: pause first (`ActionBlocked("paused")`), then `_svc()`, then (Gmail send/draft only) `gates.check_send`, then the real call. Order for READ methods (no pause check today): `_svc()` only.
- Blocked methods (all of them; a "read" is blocked too because it reaches the Google account):

| Service | Methods that raise `service_off:<name>` when off |
| --- | --- |
| gmail | `list_unread`, `get_thread`, `send`, `create_draft`, `add_label`, `mark_read` |
| calendar | `is_free`, `find_free_slots`, `create_event`, `move_event`, `cancel_event` (exception: `cancel_event` of an event id in `self._created` is still allowed, same as the pause exemption, so a just-made event can be rolled back) |
| sheets | `append_row`, `update_cell` |
| docs | `create_doc`, `append`, `read_recent` |

- `OfflineClient` (used when Google is disconnected, or a service could not be rebuilt): every method raises `ActionBlocked("not_connected")`. It is assigned with `mark_offline()` and replaced with `swap_inner(real)`. `GuardedCalendar.swap_inner` also clears `_created`.
- Constructors and method signatures of the four wrappers stay exactly as today.

### 2.3 `tools/factory.py`
- Extract `make_gmail()`, `make_calendar(cfg, store)`, `make_sheets(store)`, `make_docs()` (each = the real client constructor as used today); `build_tools/build_docs/build_sheets` keep their signatures and call them.
- `rebuild_google(tools) -> dict`, in-place, serialised by a module lock, never raises, never opens a consent flow:
  - Not `google_auth.is_connected()`: `mark_offline()` on `tools.gmail`, `tools.calendar`, `tools.sheets`, and `tools.docs` if it exists. Return `{"connected": False, "account": "", "failed": []}`.
  - Connected: inside `google_auth.no_consent()`, build each real client in its own try/except; on success `swap_inner(real)` into the SAME guard object; on failure `mark_offline()` that guard and add the service name to `failed` (exception type name only in the log). If `tools.docs is None`, create `GuardedDocs(make_docs(), tools.store)` and assign `tools.docs`. If the sheets guard wraps `NullSheets` (token lacked the scope at start-up), swap in `GoogleSheetsClient(store=tools.store)`. Then read the address with the new Gmail client's `account_address()` inside try/except (`""` on failure). Return `{"connected": True, "account": "<lowercase address or ''>", "failed": [...]}`.
- A guard object that lacks `swap_inner` (a test fake) is skipped silently.

---

## (3) Route table (runtime-builder, `app.py`; all `include_in_schema=False`, wrapped in `_view_guard`)

Common rules (same as m6-app-live 1): 401 unsigned (plain, no Basic prompt); 503 `MONITOR_TOKEN` unset; 403 cross-site POST; 403 `local requests only` on non-local requests; 415 not JSON; 413 body over 64 KB; 422 `invalid` bad JSON; 500 `{"error":"failed","message":"Something went wrong. Try again."}`. Errors via `_err(status, code, message)`. POST bodies are JSON objects; every response sets `Cache-Control: no-store` (existing middleware). No response, audit row or log ever contains token text, a token path, or exception text. Addresses may appear (they are not secrets).

All four new POST routes use `require_api_local_session`.

### 3.1 `POST /api/google/disconnect`
Body `{"confirm": true}`. Checks in this order:
1. body `confirm` is not exactly `true` -> 422 `confirm_required` "Confirm to disconnect Google."
2. `connect_status()["state"] == "running"` -> 409 `connect_running` "Finish or cancel the Google sign-in first."
3. no token present (`GOOGLE_TOKEN_FILE` unset, file missing, or no saved scopes) -> 409 `not_connected` "Google is already disconnected."
Then `google_auth.disconnect()`; `factory.rebuild_google(tools)` (now offline); kv `google_account` = `""` (kv `google_account_last` is KEPT so a later reconnect to the same address is not treated as a change); kv `poll_skip` untouched. Audit `google_disconnect` (tool `google.revoke`, result `revoked` or `not_revoked`, reason "signed-in local web page", subject "disconnect Google"). Refusals audit `google_disconnect_rejected` with the code, like the Telegram route.
200 `{"state": "disconnected", "revoked": true|false, "message": "<fixed text>"}`.
Messages: revoked true -> "Google is disconnected. The agent's access was removed on Google's side too." revoked false -> "Google is disconnected on this computer. Google could not be reached to remove access there. You can remove it at myaccount.google.com/permissions."
If the token could not be deleted: 500 `token_not_removed` "Could not remove the saved Google sign-in. Delete the token file by hand and try again." (state stays as it was).

### 3.2 `POST /api/google/change-account`
Body `{"confirm": true}`.
1. `confirm` not `true` -> 422 `confirm_required`.
2. consent running -> 409 `connect_running`.
3. credentials file missing or `GOOGLE_TOKEN_FILE` unset -> 409 `cannot_start` with the existing fixed message (`_MSG_NO_CREDS` / `_MSG_NO_TOKEN_VAR`). Nothing is revoked in this case.
Before the revoke: if kv `google_account_last` is empty and Google is connected, best-effort read the current address from `tools.gmail` (inside try/except, never blocks) and store it in `google_account_last` so the change can be detected afterwards.
Then `google_auth.change_account_in_background()`; then `factory.rebuild_google(tools)` (the token is gone, so every guard goes offline BEFORE the consent opens: nothing can send from the old account meanwhile); kv `google_account` = `""`. Audit `google_change_started` (result `revoked` or `not_revoked`, reason "signed-in local web page", subject "change Google account").
202 `{"state": "running", "message": "Waiting for you to choose an account on Google's screen.", "revoked": true|false}`. If the helper returns state `error` (token could not be removed): 500 `token_not_removed` as above. The page then polls `GET /auth/google/status` (unchanged). Cancelled or failed consent -> status `error` with the existing fixed message; with the token gone `is_connected()` is false, so the integration states are `disconnected` and the page shows "Connect Google". No half-linked state.
On success the hook runs with kind `change` (section 4).

### 3.3 `POST /auth/google/connect` (existing route, force path added)
- Guards unchanged (`require_local_session`). The route stays callable with NO body and with a non-JSON content type; those requests behave exactly as today and call `google_auth.connect_in_background()` with no arguments.
- Only when the request has `Content-Type: application/json` and the body parses to an object with `"reconnect": true` does it call `google_auth.reconnect_in_background()` instead (audit `google_reconnect_started`). A body that does not parse, or has no `reconnect` key, is treated as plain connect. The HTML redirect (`Accept: text/html` -> 303 `/signup#status`) is kept for the plain path only; a `reconnect` request always answers JSON.
- 202 `{state, message}` (same as today). Reconnect while a consent is running returns the running snapshot (202), never a second flow.

### 3.4 `POST /api/app/integrations/{service}/switch`
`service` in `gmail|calendar|sheets|docs`, else 404 `not_found` "Unknown service." Body `{"on": true|false}`; `on` missing or not a boolean -> 422 `invalid` with `fields: {"on": "true or false"}`.
- Turning ON while `google_auth.is_connected()` is false -> 409 `not_connected` "Connect Google first." Turning OFF never needs a token.
- Sets kv `svc_off:<service>` to `"1"` (off) or `""` (on). Already in the requested state: 200 with `changed: false`, no audit row.
- Audit `web_service_switch` (tool `store.kv_set`, result `<service>=on|off`, subject `<service> switch`) only when the value changed.
- 200 `{"service": "gmail", "on": false, "changed": true, "state": "<turned_off|connected|needs_attention|disconnected>"}`.
- Pause is independent: switching never changes the pause flag and the pause flag never changes a switch.
- The flag survives disconnect and reconnect (it is the owner's preference).

### 3.5 `POST /api/google/notice/dismiss`
Session + local + same-origin. Clears kv `google_change_notice`. 200 `{"state": "dismissed"}`. No audit row (display only).

### 3.6 Reads (`require_api_session`, `monitor/views.py`)
`GET /api/app/integrations` `google` object (all keys always present):
```
"google": {
  "token_present": bool, "can_connect_here": bool,            # existing
  "connected": bool,            # is_connected(): all four scopes saved
  "connecting": bool,           # consent running
  "account": "a@b.com" | null,  # kv google_account, "" -> null; ALWAYS present, even when null
  "enabled": {"gmail": bool, "calendar": bool, "sheets": bool, "docs": bool},   # False when kv svc_off:<n> == "1"
  "gmail": Conn, "calendar": Conn, "sheets": Conn, "docs": Conn,   # Conn = {state, last_ok_at, last_error_at} EXACTLY (shape unchanged)
  "restart_needed": bool,       # kv google_restart_needed == "1"
  "last_change": null | {"from": str, "to": str, "at": iso, "warnings": [{"code": str, "message": str}]}
}
```
`GET /api/app/summary`: `connections` gains `docs` (Conn shape) and the three/four states follow the rule below; NEW top-level key `google_account` (string or null). Nothing is added inside the Conn dicts, because `test_app_live` pins their key set.

State rule per service (first match wins): `disconnected` (no token, or its scopes are missing, except sheets/docs present-but-scope-missing which stay `needs_attention` as today) > `turned_off` (kv flag) > `needs_attention` (latest tool_error newer than the latest ok, as today) > `connected`. `google_states(rows, off=frozenset())` gets an optional `off` argument so existing direct callers keep working. `docs` is derived like `sheets` with `DOCS_SCOPE` and the `docs.` tool prefix in the audit scan.
`google.account` and `google_account` are read from kv only, never from the token file and never with a network call on a page load.

---

## (4) Account-change handling (runtime-builder, new `src/backoffice/monitor/google_link.py`, called from `app.py`)

`app.py` registers the hook ONCE inside `build_toolbox()` (not at import time, so tests that import the app never get a live hook): `google_auth.set_on_connected(lambda kind: google_link.on_connected(get_toolbox(), kind))`.

`on_connected(tools, kind)` (never raises; runs in the consent thread before the state flips to `connected`):
1. `info = factory.rebuild_google(tools)`. kv `google_restart_needed` = `"1"` if `info["failed"]` else `""` (this is the fallback "restart the agent" notice; the normal path is a live rebuild).
2. `new = info["account"]`; `old = kv google_account_last`.
3. kv `google_account` = `new` (may be `""` when the address could not be read).
4. Change test: it is a CHANGE when `kind == "change"` and (`new != old` or `new == ""`), or when `kind != "change"` and `old != ""` and `new != ""` and `new != old` (so a Reconnect where the owner picked another account on Google's screen is handled the same way). Same address, or first ever connect (`old == ""` and kind not `change`) is NOT a change: only rebuild and cache the address. An unreadable address after a `change` flow is treated as a change (the cleanup is safe, it only resets mailbox-bound ids).
5. If `new != ""`: kv `google_account_last` = `new`.
6. Audit `google_connected` (tool `google.connect`, result `kind=<kind>` plus `address=<new or unknown>`).
7. If it is a change, run the cleanup below and audit `google_account_changed` (result `from=<old or unknown>, to=<new or unknown>`, reason `<n> threads stopped, <m> approvals held, <r> row refs cleared`).

Cleanup, each step in its own try/except so one failure never stops the rest (a step that failed adds a warning `cleanup_incomplete:<step>`):

| Mailbox-bound thing | What happens | Why |
| --- | --- | --- |
| Cached own address (`GmailClient._me`) | Gone with the replaced client object (step 1). Loop guard and `from_me` use the new address. | `rebuild_google` |
| Toolbox clients | Live rebuild inside the existing guard objects (`swap_inner`); no `build_toolbox()`, no restart. Failure of one service -> that service offline + `google_restart_needed`. | `main()` and the scheduler keep the same `Toolbox` |
| kv `sheets_id`, `sheets_url`, `sheets_told` | Set to `""`. The existing create-on-first-use path makes a new spreadsheet and tells the owner once. | The old ids 404 or are denied on the new account |
| kv `notes_doc_id`, `research_doc_id` | Set to `""`. `owner_intent._doc_id` creates new docs on first use and tells the owner once. | same |
| Env `SHEETS_ID`, `NOTES_DOC_ID`, `RESEARCH_DOC_ID`, `GOOGLE_CALENDAR_ID` (the last only when not empty and not `primary`) | Cannot be cleared from the process. Warnings `env_sheets_id`, `env_notes_doc_id`, `env_research_doc_id`, `env_calendar_id` (fixed texts, section 8). The id VALUE is never put in the warning. | env beats kv in `_lookup` and `_doc_id` |
| `Client.sheets_row`, `Quote.sheets_row`, `Document.sheets_row` | `store.clear_sheets_refs()` via `getattr` (see Contract change 2). The next booking re-appends the client row to the new sheet. | Old row numbers would overwrite other rows in the new sheet |
| Calendar | The new account's primary calendar is used (`GOOGLE_CALENDAR_ID` defaults to `primary`). Existing bookings stay in the store; their events stay on the old calendar; moving or cancelling such a booking will fail with an owner alert. Warning `old_calendar_events` when the store has future confirmed bookings with an event id (count only). | No cross-account event copy is attempted |
| Open threads (Store `Thread.status` in `open`, `waiting_client`, `waiting_owner`) | Set to `stopped` (via `upsert_thread`) so chasing never sends a follow-up on an old-mailbox thread id. Quote chasing already skips stopped threads. Count in the audit reason. | Thread ids belong to the old mailbox |
| Pending approvals (every `Approval` with `decision == "pending"` and `kind != "config_draft"`) | Their ids are merged into kv `google_stale_approvals` (JSON list of ints, never shrinks). Core refuses to Approve/Edit them (section 5.4). Config drafts are mailbox-independent and are left alone. | The approval payload has no mailbox marker; an id snapshot needs no contract change |
| Audit log, clients, bookings, quotes, documents | Kept (they are the business's records). | Rule 10 |
| Processed-mail idempotency (`poll._done`) | Nothing to do: it is keyed by Gmail message id, and the new mailbox has different ids. | `scheduler/poll.py` |
| `trust.owner_email_domains` | NOT changed (rule 14). Warning `lookalike_domains` when the list is non-empty and the new address's domain is not in it (or the address is unknown). | The owner can ask for it by Telegram, which creates a confirmed draft |
| `poll_skip` | Set to `""`. | A new account starts clean |

Then kv `google_change_notice` = JSON `{"from", "to", "at" (clock.now iso), "warnings": [{code, message}]}` (no tokens, no ids). `views` returns it as `google.last_change`; `POST /api/google/notice/dismiss` clears it.

`on_connected` for `kind == "connect"` on a brand-new install (no kv, nothing to clean) only rebuilds, caches the address and audits.

---

## (5) What core does with the new reasons (core-builder work IS needed)

The lead plan assumed "core already handles ActionBlocked". It does not: only `paused` is special; every other reason becomes `failed` + an owner alert with the raw code, a calendar read raises through `process_input` as a pipeline error, `poll._done` never retries a `failed` mail, and `proactive` drops the reminder via `mark_blocked`. Core changes (core-builder; no other agent touches `core/`):

### 5.1 `core/blocked.py` (new, tiny, pure)
```
def is_hold(reason: str) -> bool        # reason startswith "service_off:" or == "not_connected"
def service_of(reason: str) -> str      # "gmail" | "calendar" | "sheets" | "docs" | "google"
def blocked_text(reason: str) -> str    # plain language, no codes
```
`blocked_text`: `paused` -> "I am paused (send resume)."; `rate_limited` -> "the hourly email limit was reached"; `no_disclosure` -> "the email was missing the AI notice"; `service_off:gmail` -> "Gmail is switched off in Integrations."; `service_off:calendar` -> "Google Calendar is switched off in Integrations."; `service_off:sheets` -> "Google Sheets is switched off in Integrations."; `service_off:docs` -> "Google Docs is switched off in Integrations."; `not_connected` -> "Google is not connected. Connect it in Integrations."; anything else -> "blocked".
Every owner-facing place that prints `b.reason` uses `blocked_text`: `act.py` (alerts at lines 104, 121, 199), `records._send_or_result` line 78, `owner_intent._write` line 142 and `_read_notes`, `approvals` details, `proactive` line 193.

### 5.2 Hold semantics (same as `paused` for outcomes, different text)
Wherever core compares `b.reason == "paused"` to choose outcome `paused` (not `failed`), use `b.reason == "paused" or is_hold(b.reason)`: `act.act_booking` (lines 102, 113-119), `act.act_clarify` (198), `records._send_or_result` (77), `approvals._execute` and `reject_approval` (52, 150), `proactive` send branch (182), `owner_intent._write`. Effect: a mail whose reply is blocked because Gmail was switched off mid-flight ends as `outcome:paused`, stays unread, and `poll._done` retries it after the switch is turned back on. Nothing is dropped and nothing is half-sent. `act_booking`'s rollback of an already-created calendar event on a hold behaves like the paused case.

### 5.3 Calendar off: booking requests are held for the owner
In `core/pipeline._run`, wrap BOTH the `R.handle(...)` call (records kinds: reschedule/cancel/quote) and the `confirm_booking` block (`choose_slot`, `render_offer_question`, `_is_pick`) in `try/except ActionBlocked as b`. If `is_hold(b.reason)` and the service is `calendar` or `google`: reset `rec, svc, slot, picked, offer, extra` and set
`decision = Decision(action="ask_owner", proposed=<the proposed kind before the failure>, reason=blocked_text(b.reason), needs_owner_because=blocked_text(b.reason) + " I cannot check free times, so this is yours to decide.", flags=decision.flags)`;
the normal `act_ask_owner` then stores the approval and tells the owner; no customer email is sent. Any other `ActionBlocked` keeps today's behaviour (re-raise). `approvals._execute`: wrap its `choose_slot`/`execute_reschedule` calls; on a hold return `ActResult(outcome="failed", detail=blocked_text(reason) + " Switch it on, then approve again.")` (the approval stays pending, per `owner_commands.decide`).

### 5.4 Stale approvals (old mailbox)
`approvals.execute_approval`: read kv `google_stale_approvals` (JSON list; a missing or malformed value means none). If `approval.id` is in it, return `ActResult(outcome="failed", detail="This email came to your previous Google account, so nothing was sent. Reject it, or write to the customer yourself.")` BEFORE any tool call (so no calendar event is created in the new calendar). `reject_approval` for a stale id: `decide_approval(..., "rejected")` and return `ActResult(outcome="acted", detail="rejected; nothing was sent")` without the picked-slot email. The web decide route and Telegram both go through these two functions, so both are covered.

### 5.5 No owner spam for records that were switched off on purpose
`records._sheet` and `act.sync_client_row`: on `ActionBlocked` with `is_hold(reason)` and service `sheets` or `google`, do not call `ctx.alert`; the existing `tool_blocked` audit row is the record. Quote, invoice and client data still save to the store. (Row refs stay empty; they are not back-filled when Sheets is switched on again. Accepted; documented in the copy.)
`owner_intent`: Docs off or not connected -> owner message "Your note was not saved: Google Docs is switched off in Integrations." via `blocked_text`; `tools.docs is None` path unchanged.

### 5.6 Proactive jobs (`core/proactive.py`, send branch line 181-195)
On `is_hold(b.reason)`: audit `job_held` (tool `gmail.send`, result `held: <service_of>`), return `ActResult(outcome="paused", detail="held")`, NO owner alert, NO `mark_blocked`, so the reminder or chase is retried on a later tick. (The scheduler also skips these jobs up front, section 6; this is the defence in depth.)

---

## (6) Scheduler (runtime-builder)

`scheduler/poll.py`:
- `poll_once`: keep `if is_paused(): return 0` first. Then `try: msgs = tools.gmail.list_unread(20) except ActionBlocked as b:` -> `_note_skip(tools, b.reason)`; return 0. Any other exception behaves as today. A successful `list_unread` clears kv `poll_skip`.
- `_note_skip(tools, reason)`: if kv `poll_skip` already equals `reason`, do nothing; else set it and append ONE audit row `poll_skipped` (input_id `poll-skip:<reason>:<iso>`, input `scheduler: mail polling`, tool `gmail.list_unread`, result `reason`, reason "Gmail is switched off or Google is not connected; polling resumes on its own"). So at most one row per state change, never one per tick, never a traceback.
- `scheduler/jobs.run_due`: when kv `svc_off:gmail == "1"` or kv `poll_skip` is non-empty, skip `appointment_reminders`, `quote_chasing`, `reply_chasing` (all send customer email) and append one `jobs_held` audit row per state change (dedupe through kv `poll_skip`'s value). `daily_summary` and `weekly_report` still run (they use the owner channel; the weekly report's Sheets row is already an audited best-effort step).

---

## (7) Revoke spec (integrations-builder, `google_auth._revoke_and_delete()`)

1. Read the token file JSON in a try/except. Pick `refresh_token` if present, else `token`. Nothing else is read, kept, logged or returned. If the file is missing, empty or unreadable: skip the HTTP call (`revoked=False`).
2. Call `_post_revoke(token) -> int | None`, a module-level function that is the ONLY place that does the HTTP call. It runs `requests.post("https://oauth2.googleapis.com/revoke", data={"token": token}, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)` and returns the HTTP status, or `None` on any exception. The token goes only in the request body over HTTPS: never in the URL, never in a header, never in a log. `requests` is already a dependency of `google-auth`.
3. `revoked = (status == 200)`. Status 400 (token already invalid or already revoked), any other status, or `None` all mean `revoked=False`; none of them is an error for the caller.
4. Delete the token file whatever Google answered. If `os.remove` fails, try overwriting the file with `{}`; if that fails too return `removed=False` (callers answer 500 `token_not_removed`).
5. Log only fixed words and the HTTP status code (for example `google revoke: status 200`). The token variable is deleted from the frame after the call. No exception text is logged or returned.
6. Tests MUST fake `_post_revoke` (or patch `requests.post`) and must never reach the real endpoint; an autouse test guard fails any test where the real `requests.post` is called. Tests assert the fake received the token ONLY as its argument and that the token string appears in no response, audit row, log record or message.

---

## (8) Copy table (plain user language; all inserted with `textContent`)

| Where | Text |
| --- | --- |
| Integrations, Google card heading | "Google" |
| Card line, connected, address known | "Connected as {address}" |
| Card line, connected, address unknown | "Connected. The address will show after the next Google sign-in." |
| Card line, not connected | "Not connected. Connect Google so the agent can read your email, book your calendar and save your records." |
| Card note under the line | "This is the email account the agent reads and sends from. Customers see it as the sender." |
| Button | "Change email account" |
| Change confirm title | "Change the email account?" |
| Change confirm body | "You will pick the Google account on Google's own screen. The agent will then read and send email from it. Your old emails stay where they are and are not deleted. Waiting approvals for old emails cannot be sent from the new account. Bookings already made stay on the old calendar. A new records sheet and notes document are made for the new account." |
| Change confirm buttons | "Change account" / "Keep current account" |
| After start | "Finish choosing the account on Google's screen." |
| Cancelled or failed | "Google sign-in did not finish. The agent is not connected. Press Connect Google to try again." |
| Button | "Disconnect Google" |
| Disconnect confirm title | "Disconnect Google?" |
| Disconnect confirm body | "The agent stops reading email, booking and saving records until you connect again. Your Google data is not deleted. The agent's access is also removed on Google's side." |
| Disconnect confirm buttons | "Disconnect" / "Keep connected" |
| Disconnect result (revoked true) | "Google is disconnected. The agent's access was removed on Google's side too." |
| Disconnect result (revoked false) | "Google is disconnected on this computer. Google could not be reached to remove access there. You can remove it at myaccount.google.com/permissions." |
| Reconnect button (existing) | "Reconnect Google" with note "Use this if Google says access ran out or was removed." |
| Switch labels | "Gmail", "Google Calendar", "Google Sheets", "Google Docs", each with an On/Off switch (`role="switch"`, `aria-checked`) |
| Effect line, Gmail on | "Reads customer email and sends replies, each marked as sent by an AI assistant." |
| Effect line, Gmail off | "Switched off. New emails are not read and no replies are sent. Emails that arrive meanwhile are handled when you switch it back on." |
| Effect line, Calendar on | "Checks free times and adds bookings." |
| Effect line, Calendar off | "Switched off. The agent cannot check free times, so booking requests are sent to you to decide." |
| Effect line, Sheets on | "Saves quotes and invoice details to your sheet." |
| Effect line, Sheets off | "Switched off. Quotes and invoice details are not saved to your sheet. They stay in the agent's own records." |
| Effect line, Docs on | "Saves your notes and research to Google Docs." |
| Effect line, Docs off | "Switched off. Notes and research are not saved to Google Docs." |
| Switch-off confirm (Gmail, Calendar only) | "Switch off {Gmail / Google Calendar}? {effect line off}" with buttons "Switch off" / "Keep on" |
| Badge for the state `turned_off` | "Switched off" |
| Banner when Gmail is switched off (dashboard, integrations) | "Gmail is switched off. New customer emails are not being read." button "Switch on" |
| Existing "Gmail lost access" banner | shown only for `disconnected` / `needs_attention`, never for `turned_off` |
| Toasts | "Gmail switched off." / "Gmail switched on." (same for each service); 409 `not_connected` -> "Connect Google first."; 409 `connect_running` -> "Finish the Google sign-in first."; 409 `cannot_start` -> the server message; 403 local -> "Do this on the computer that runs the agent." |
| `restart_needed` | "Google is connected, but the agent needs a restart to finish. Close it and start it again." |
| Last-change card | "Email account changed from {from} to {to}." plus one line per warning; button "Got it" |
| Warning `env_sheets_id` | "Your settings file (.env) still names the old spreadsheet (SHEETS_ID). Remove that line and restart so a new sheet can be made." |
| Warning `env_notes_doc_id` / `env_research_doc_id` | "Your settings file (.env) still names the old notes (or research) document (NOTES_DOC_ID / RESEARCH_DOC_ID). Remove that line and restart." |
| Warning `env_calendar_id` | "Your settings file (.env) names a calendar (GOOGLE_CALENDAR_ID) from the old account. Change it, or remove it to use the new account's main calendar." |
| Warning `old_calendar_events` | "{n} upcoming bookings are on the old calendar. Moving or cancelling them from here will not work." |
| Warning `lookalike_domains` | "Impersonation checks still use your old email domain. Ask the agent on Telegram to add the new one." |
| Warning `sheets_refs_not_cleared` | "Old spreadsheet row links could not be cleared. Quote and client rows may be written to the wrong place." |
| Note `new_records` (always on a change) | "A new records sheet and notes document will be made the first time they are needed." |
| Profile page, "Business email" label | "Business email" |
| Profile helper text (`monitor/web/onboarding/profile.html`) | "This is the address customers see in your emails. The agent reads and sends from your connected Google account (shown on Integrations)." |
| Approval refusal (core, stale) | "This email came to your previous Google account, so nothing was sent. Reject it, or write to the customer yourself." |
| Setup note (docs-writer, `TODO.md`) | "If the Google Cloud consent screen is in Testing mode, every new address must be added as a test user, or the app must be published. Otherwise Google shows 'Access blocked'." |

---

## (9) File split (no file is edited by two agents)

| Owner | Files |
| --- | --- |
| architect (done) | `docs/plans/m6-google-link.md`; `src/backoffice/contracts/db.py` (comment only) |
| integrations-builder | `src/backoffice/tools/google_auth.py`, `tools/gmail.py`, `tools/pause_guard.py`, `tools/factory.py` |
| runtime-builder | `src/backoffice/app.py`, `monitor/views.py`, `monitor/google_link.py` (new), `scheduler/poll.py`, `scheduler/jobs.py`, `store/sqlite.py` (`clear_sheets_refs`), `monitor/web/app/integrations.html`, `monitor/web/app/dashboard.html`, `monitor/web/app/app.js`, `monitor/web/app/app.css`, `monitor/web/onboarding/profile.html` (helper text only) |
| core-builder | `src/backoffice/core/blocked.py` (new), `core/act.py`, `core/records.py`, `core/approvals.py`, `core/pipeline.py`, `core/proactive.py`, `core/owner_intent.py`, `core/owner_text.py` |
| tester | `tests/test_google_link.py` (new) plus the updates in section 11 |
| reviewer | `docs/reviews/m6-google-link.md` |
| docs-writer | `TODO.md` (setup note, section 8 last row) |

Order (max 2 builders at once): round 1 = integrations-builder + runtime-builder in parallel (they meet only at the seam in section 1 and the factory function names in section 2.3). Round 2 = core-builder (small). Then tester, reviewer. Runtime-builder may stub the seam locally while the integrations-builder works; stubs are not committed.

## (10) Edge cases (builders read)
- Consent state: `change_account_in_background` while a consent is running returns the running snapshot (the route already answered 409 first).
- Disconnect with a partial token (some scopes): allowed (`token_present` is true); `is_connected()` is false but a token exists.
- Switching a service ON that has no scope in the token cannot happen: `is_connected()` needs all four.
- Docs guard may be `None` in the toolbox at start-up (token lacked the scope). Switch routes still store the flag; `rebuild_google` creates the guard after a connect.
- `sheets` guard wrapping `NullSheets`: the switch check still applies (NullSheets logs only), so a stored flag never errors.
- The hook runs in the consent thread; it must not hold `google_auth._lock` while it works (`_run_connect` releases it before calling `hook`).
- `get_toolbox()` inside the hook must return the existing toolbox (it does once `build_toolbox()` has run; if it is None the hook builds nothing, audits `google_connected` with result `no toolbox`, and sets `google_restart_needed`).
- Pause beats a switch for write order, but both block; neither unblocks the other.
- A booking confirmation blocked mid-flight by "Gmail switched off" is rolled back (calendar event cancelled) and ends `outcome:paused`; the mail stays unread.
- Turning Calendar on again does not auto-approve anything: held approvals still need the owner.

## (11) Acceptance criteria (tester: real functions or `TestClient`, fake Google, no live API)

Routes and guards
1. Each of the 5 new POST routes (`/api/google/disconnect`, `/api/google/change-account`, `/api/app/integrations/{service}/switch`, `/api/google/notice/dismiss`, and `POST /auth/google/connect` with `{"reconnect": true}`): no session -> 401 plain; `MONITOR_TOKEN` unset -> 503; Bearer accepted for the `/api/*` ones.
2. Cross-site POST (`Sec-Fetch-Site: cross-site` or foreign `Origin`) on each -> 403 and no state change.
3. Non-local request (`X-Forwarded-For`, or a non-loopback Host/client) on each -> 403 `local requests only`; nothing revoked, nothing deleted, no kv change.
4. Non-JSON content type -> 415, body over 64 KB -> 413, malformed JSON -> 422 `invalid` on the three `/api/*` POST routes.
5. Disconnect with no `confirm` or `confirm: false` or `"true"` (string) -> 422 `confirm_required`; nothing revoked.
6. Disconnect with no token file -> 409 `not_connected`; with `GOOGLE_TOKEN_FILE` unset -> 409 `not_connected`.
7. Disconnect while a consent is running -> 409 `connect_running`; the fake revoke was not called.

Disconnect and revoke
8. Disconnect with the fake revoke answering 200 -> 200 `{state:"disconnected", revoked:true, message}`; the token file is gone; `is_connected()` is false; kv `google_account` is `""` and `google_account_last` is unchanged.
9. Fake revoke answering 400 -> 200 `revoked:false`; token file still deleted.
10. Fake revoke raising (timeout/ConnectionError) -> 200 `revoked:false`; token file still deleted; no exception text in the body.
11. Fake `_post_revoke` is called exactly once with the `refresh_token` value (falls back to `token` when no refresh token); a recording stub of `requests.post` shows URL `https://oauth2.googleapis.com/revoke`, `data={"token": ...}` only, `timeout=10`, token not in URL or headers.
12. The token string and the token file path appear in NO response body, audit row field, `caplog` record or `Store.kv` value after disconnect, change-account and reconnect (scan all of them).
13. `os.remove` and the blank-overwrite both failing -> 500 `token_not_removed`; state unchanged; no audit row claims success.
14. After a successful disconnect: audit row `google_disconnect` (result `revoked` or `not_revoked`); `tools.gmail/calendar/sheets/docs` raise `ActionBlocked("not_connected")` on every method; `poll_once` returns 0 without raising; second disconnect -> 409 `not_connected`.

Change account and consent
15. `change_account_in_background` runs `flow.run_local_server` with `prompt="select_account consent"`, `port=0`, `timeout_seconds=300` (fake `InstalledAppFlow`; assert the kwargs exactly). The plain connect path passes NO `prompt` kwarg. Reconnect passes `prompt="consent"`.
16. Order check with a call log: revoke, token delete, guards offline, consent start. Credentials file missing -> 409 `cannot_start` and the call log shows NO revoke and the token file still exists.
17. Change-account while a consent is running -> 409 `connect_running`, nothing revoked.
18. Change-account with no token file works as a plain consent with the chooser prompt (`revoked:false`).
19. Change-account 202 body is `{state:"running", message, revoked}`; polling `GET /auth/google/status` reaches `connected` after the fake consent writes a four-scope token.
20. Cancelled or failed consent (fake flow raises) -> status `error` with the fixed message; `is_connected()` false; integrations show `disconnected`; guards offline; no token file; never "connected".
21. A consent that returns fewer than four scopes under a prompt flow -> `error` with the partial message; an existing token file is NOT overwritten (Reconnect case).
22. `google_auth.no_consent()`: `get_credentials` raises `ConsentNeeded` instead of calling `run_local_server`; `factory.rebuild_google` with no token never calls `run_local_server` and never constructs a real client.

Reconnect
23. `POST /auth/google/connect` with `{"reconnect": true}` when all four scopes are already saved starts a consent (fake flow called once) and does NOT delete the old token first; state `running`.
24. The same POST with no body, with `Accept: text/html` (still 303 `/signup#status`), and with `{}` calls plain `connect_in_background()` with zero arguments (existing `calls == [1]` tests stay green).
25. Reconnect while running returns the running snapshot; the fake flow ran once.

Account address and change handling
26. After a successful connect (hook `on_connected(tools, "connect")`) the address from the fake Gmail profile is stored lowercased in kv `google_account` and `google_account_last`, and `GET /api/app/integrations` returns `google.account` equal to it and `GET /api/app/summary` returns `google_account`; no network call is made by the GET (fake profile call counter unchanged).
27. `google.account` and `google_account` are present with value `null` when nothing is cached (key-subset contract test stays green).
28. Account change A -> B (`kind="change"`): audit row `google_account_changed` with `from=a..., to=b...`, no token text; kv `google_account` = B, `google_account_last` = B; `google_change_notice` has the warnings.
29. Same-address reconnect (A -> A) and the first connect on a fresh store: no `google_account_changed` row, kv ids and row refs untouched, threads untouched.
30. Reconnect where the owner picked another account (`kind="reconnect"`, old A, new B) is handled exactly like a change.
31. Change with an unreadable new address (profile call raises): treated as a change; `google_account` is `""`; `google_account_last` is NOT overwritten.
32. kv `sheets_id`, `sheets_url`, `sheets_told`, `notes_doc_id`, `research_doc_id` are `""` after a change; the next sheet append creates a new sheet (fake create counter 1) and the owner is told once.
33. With env `SHEETS_ID`, `NOTES_DOC_ID`, `RESEARCH_DOC_ID` and `GOOGLE_CALENDAR_ID=other` set, `last_change.warnings` contains `env_sheets_id`, `env_notes_doc_id`, `env_research_doc_id`, `env_calendar_id`; no id VALUE appears in the notice. With `GOOGLE_CALENDAR_ID=primary` no `env_calendar_id`.
34. After a change, clients, quotes and documents have `sheets_row == ""` (`clear_sheets_refs`), and the next `sync_client_row` appends a new row instead of calling `update_cell`. A store without `clear_sheets_refs` adds warning `sheets_refs_not_cleared` and the change still completes.
35. After a change, threads that were `open`, `waiting_client` or `waiting_owner` are `stopped`; `done` and already `stopped` threads are unchanged; `quote_chasing` and `reply_chasing` send nothing for them.
36. Pending `action` and `owner_task` approvals existing at change time are in kv `google_stale_approvals`; a pending `config_draft` is not; an approval created after the change is not.
37. `execute_approval` on a stale id returns `failed` with the "previous Google account" text, makes NO calendar or Gmail call, and the approval stays pending; `reject_approval` on a stale id records `rejected` and sends nothing; both through the Telegram/WhatsApp path and `POST /api/app/approvals/{id}/decide`.
38. After a change the loop guard uses the NEW address: a fake Gmail whose profile now returns B skips mail from B in `list_unread` and no longer skips mail from A; `get_thread` marks `from_me` for B.
39. `trust.owner_email_domains` and every other config value are byte-identical before and after (no config write); the warning `lookalike_domains` appears only when the list is non-empty and lacks the new domain.
40. Rebuild failure of one service (fake constructor raises): that guard is offline (`not_connected`), others work, kv `google_restart_needed == "1"`, `google.restart_needed` is true; a later successful connect clears it.
41. `rebuild_google` mutates the SAME `tools.gmail/calendar/sheets/docs` objects (identity preserved), creates `tools.docs` when it was `None`, and replaces `NullSheets` with the real Sheets client.
42. `GuardedCalendar.swap_inner` clears `_created`.

Per-service switches
43. `POST .../switch` with `{on:false}` for each of gmail, calendar, sheets, docs: 200 `{service, on:false, changed:true, state:"turned_off"}`; kv `svc_off:<n> == "1"`; audit row `web_service_switch`. `{on:true}` -> kv `""`, state `connected`. Repeating the same value -> `changed:false` and no new audit row.
44. Unknown service -> 404 `not_found`; `on` missing or not boolean -> 422 `invalid` with `fields.on`; turning ON without a token -> 409 `not_connected`; turning OFF without a token -> 200.
45. With a service off, EVERY method in the section 2.2 table raises `ActionBlocked("service_off:<name>")` and the inner fake client records NO call (parametrised over the table, including the reads). With it back on every method works.
46. The switch test is exact: kv values `None`, `""`, `"0"`, `"true"` all mean ON; only `"1"` means off.
47. Order: paused AND off -> `ActionBlocked("paused")` for writes; off and not paused -> `service_off:<n>`; Gmail `send` when off does not call `check_send` and does not call `record_email_sent`.
48. `GuardedCalendar.cancel_event` of an event id created by the same wrapper still works while Calendar is off (rollback exemption); an unknown event id is blocked.
49. Pause independence: switching a service never changes `store.is_paused()`; pausing never changes a `svc_off` value.
50. The switch is enforced in the wrapper even when called directly (not via the route).

States in the JSON
51. `google.enabled` has the four booleans; a switched-off service shows `state: "turned_off"` in `google.<svc>` and `summary.connections.<svc>`; a disconnected token shows `disconnected` even when the flag is set; every Conn dict has exactly `{state, last_ok_at, last_error_at}`; `summary.connections.docs` exists.
52. `google_states(rows)` still works with a single argument (default `off`).

Scheduler and core behaviour
53. Gmail off: `poll_once` returns 0, makes no mail call that touches the fake beyond the blocked one, writes exactly ONE `poll_skipped` audit row over three consecutive ticks, sets kv `poll_skip`; switching Gmail on clears `poll_skip` on the next successful poll and mail is processed again.
54. Gmail off: `run_due` skips reminders, quote chasing and reply chasing (no `send_*` call, no `mark_blocked`, entities still due) and writes ONE `jobs_held` row; daily summary still runs; after switching on, the due reminder is sent.
55. A customer send reaching the wrapper while Gmail is off (race) in `send_followup`: audit `job_held`, outcome `paused`, no owner alert, entity not marked blocked.
56. Calendar off, booking email arrives: no pipeline error, no customer email, no calendar call; an `asked_owner` outcome with an approval whose reason mentions Calendar being switched off; the mail is labelled needs-owner. Approve while still off -> `failed` with "Switch it on, then approve again", approval still pending; after switching on, Approve books and confirms.
57. Calendar off, reschedule and cancel emails: held for the owner the same way (no raw `service_off:` text anywhere in the owner message).
58. Sheets off: a quote request still replies to the customer and saves to the store; NO owner alert; an audit `tool_blocked` row exists; no `sheets_row` is stored.
59. Docs off: an owner "note" command answers "Your note was not saved: Google Docs is switched off in Integrations."; no code text.
60. Gmail switched off mid-booking (calendar event created, then the send is blocked): event cancelled, final outcome `outcome:paused`, mail stays unread, and `poll._done` retries it once Gmail is back on.
61. No owner-facing message, alert or approval text produced by core contains the strings `service_off:` or `not_connected` (scan all fake-owner messages in the above tests).
62. Disconnected state: `poll_once`, `run_due` and the owner Approve path produce no traceback and no per-tick `log.exception`; at most one audit row per state change.

Front end and copy
63. `integrations.html` has the Change email account, Disconnect Google and Reconnect Google controls, four switches, and the confirm panels; all dynamic text is set with `textContent` (no `innerHTML` with API data; the address is rendered via `textContent`).
64. `app.js` maps the state `turned_off` to the badge "Switched off" (enum-mapping contract test), shows the "lost access" banner only for `disconnected`/`needs_attention`, and every `res.data.<key>` it reads exists in the real responses (`state`, `message`, `error`, `revoked`, `on`, `changed`, `service`).
65. The copy table strings appear verbatim in the page or JS (spot check: "Change email account", "Disconnect Google", "Switched off", the Profile helper text).
66. `profile.html` contains the helper text and the field is still saved as `contact.email` only.

## (12) Existing tests likely to break (tester updates; do not delete coverage)
- `tests/test_app_live.py` `test_contract_action_responses` (~line 1823): the `allowed` key set must gain `revoked`, `on`, `changed`, `service` if `app.js` reads them. `test_contract_enums_have_a_mapping_in_app_js`: add `turned_off`. `test_contract_integrations_telegram_and_settings_keys` (line 1786-1795) should stay green because the Conn shape and `google` keys only grow; confirm. Tests around line 1424-1460 (`google_states`, `can_connect_here`) must still pass with the extra keys (`connected`, `connecting`, `account`, `enabled`, `docs`, `restart_needed`, `last_change`). HTML data-attribute contract list (~line 1873) grows for `integrations`.
- `tests/test_local_auth.py`: the zero-arg `fake()` for `connect_in_background` and `calls == [1]` must keep passing (plain connect untouched); `_run_connect` tests (lines ~460-495) patch `get_credentials` with a `timeout_seconds` signature (plain path must not pass `prompt`). Add an autouse fixture that calls `google_auth.set_on_connected(None)` and a guard that fails on a real `requests.post`.
- `tests/test_m2d_units.py` (line ~113 `GuardedDocs(inner, store)` and the pause tests) and `tests/test_m5_records.py` (line ~681 `GuardedSheets(GoogleSheetsClient(svc, store), store)`): these construct wrappers with a real or minimal store; the new `kv_get` read must not raise for them (minimal fakes without `kv_get` count as ON).
- `tests/fakes.py` `RecordingToolbox`/`make_toolbox`: unchanged signature; any test that counts `kv_get` calls or `audit_rows` rows may see the extra `svc_off:*` reads (reads only, no rows).
- `tests/test_m5_records.py` and `tests/test_m4_*`: owner-alert expectations for blocked reasons other than `paused` (none expected with the new codes, but the `blocked_text` mapping changes the text of non-paused alerts such as rate limit: assert text in tests that match the old raw reason).
- `tests/test_onboarding_pages.py`: any assertion on the Profile page "Business email" text.
- `tests/test_contracts.py` (`FStore`): untouched unless the owner approves the Protocol change; then add `clear_sheets_refs`.
- Any test that polls with a store lacking `kv_get`/`kv_set` (poll skip writes use them inside try/except; they must not raise).

## (13) Deviations from the lead plan (decided here, flagged for the lead)
1. Calendar off is NOT left to "existing ActionBlocked handling": core needs the changes in section 5 (the mail would otherwise end as a pipeline error and never be retried; the owner would see raw codes).
2. `enabled` is a separate map `google.enabled`, not a key inside each Conn dict, because `tests/test_app_live.py` pins the Conn key set.
3. Reconnect does not delete the old token before consent (the lead plan allowed it); it keeps it until a four-scope grant replaces it. Reconnect uses `prompt="consent"` so a refresh token is returned again. Change-account uses `select_account consent`.
4. Account change side effects hang on "consent succeeded" (a hook), not on the route, and fire for any flow whose new address differs from the last known one.
5. Added: `Client/Quote/Document.sheets_row` reset, thread stop, stale-approval id snapshot, `sheets_url`/`sheets_told` kv, `GOOGLE_CALENDAR_ID` env warning, `google.last_change` card, `POST /api/google/notice/dismiss`, `restart_needed` fallback.
6. The hold-type reasons behave like `paused` in core's outcome mapping (retry later) rather than `failed`.

## Open questions (RESOLVED by owner decisions)
1. [x] Contract change 1 (`ActionBlocked` annotation): APPROVED (widening applied).
2. [x] Contract change 2 (`Store.clear_sheets_refs` in the Protocol): APPROVED (in the Protocol).
3. [x] Stale approvals are SHOWN, with Approve refused and a clear message (not hidden).
4. [x] Order: integrations + runtime first, then core.
Review N8 follow-up: all kv keys used by google-link / pause-notice work are now listed in the reserved-key comment in `src/backoffice/contracts/db.py`.
