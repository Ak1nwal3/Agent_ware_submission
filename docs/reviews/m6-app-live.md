# Review: m6-app-live

Scope: `src/backoffice/app.py` (the /app routes, the `/api/app/*` API, decide, disconnect, the /monitor redirect), `src/backoffice/monitor/views.py`, `src/backoffice/monitor/web/app/*` (12 html files, app.js, app.css), `onboarding/review.html`, `tests/test_app_live.py`, `tests/test_app_pages.py`.
Checked against: `docs/plans/m6-app-live.md` (61 criteria), the lead design `radiant-skipping-newt-...md`, and AGENTS.md rules 3, 5, 9, 10, 12, 13, 14 and 15.
Test run: `tests/test_app_live.py` and `tests/test_app_pages.py` give 440 passed locally. The lead reports 1664 passed for the full suite.

Other uncommitted changes in the tree (`channels/telegram.py`, `contracts/*`, `store/config_loader.py`, `onboarding/*.html`, `onboarding.js`, `styles.css`) are listed in the m6-onboarding-live file split. They are not part of this review and are not counted as ownership violations.

**Result: 0 BLOCKING, 9 NIT.**

---

## BLOCKING

None.

---

## NIT

### N1. A copy line says only Telegram can approve requests, but this site can too
`src/backoffice/monitor/web/app/app.js:1031` (settings > telegram): "Only this Telegram account can give commands, approve requests or change settings."
- The Approvals page on this same site approves requests: rule 9 has a documented exception for the signed-in session. The page therefore misstates who can approve, which is the kind of claim the copy-truth table (section 4) exists to prevent.
- Fix: "Only this Telegram account can give commands or confirm settings changes. Requests can also be approved by you, signed in on this site."

### N2. Notifications copy says pause stops "customer emails only"
`app.js:1024`: "Pause stops customer emails only, so you still get alerts."
- Copy-truth row 2 found that pause also stops reading new email (`poll_once` returns 0). The dashboard already says this correctly.
- Fix: "Alerts about failures stay on. Pause stops customer emails and reading new email; you still get alerts."

### N3. "Telegram" is hard-coded on WhatsApp installs
- Locations:
  - `app.js:579` "Answer this on Telegram."
  - `app.js:653` "Answering here or on Telegram..."
  - `app.js:911` `changeLine` "tell the agent on Telegram. Changes are confirmed on Telegram first."
  - `app.js:980` and `app.js:1013` "Sent to you on Telegram"
- Separately, `views.approval_item` (`views.py:340`) ignores its `owner_channel` parameter and always returns `decide_via="telegram"` for config drafts.
- Failure: on `OWNER_CHANNEL=twilio` the pages send the owner to a channel that does not exist on that install.
- Fix:
  - Add a `chan()` helper that returns `summary.owner_channel === "whatsapp" ? "WhatsApp" : "Telegram"` and use it in these strings.
  - Pass `owner_channel` through to `decide_via`.

### N4. "N actions failed today" counts rows, not actions
- Code: `views.py:487` (`failed = sum(... x["outcome"] == "Failed")`) and `app.js:224`.
- Failure: one send that fails twice writes `tool_error` (first try), `tool_error` (retry) and then `outcome:failed` (`core/act.py:51-58`). That is three Failed rows, so the banner says "3 actions failed today" when only one did. The count is higher than the truth, never lower, and it follows the plan's own definition, so this is not blocking.
- Fix: count distinct `input_id` among today's Failed rows, or reword to "N failed steps today".

### N5. An action that ran while its approval stayed pending is reported as "Not done"
`app.py:849-866` (`_decide_sync`):
- Scenario: the newest key row is `owner_approve:acted` or `owner_approve:clarified`, but the approval is still pending because `st.decide_approval` raised after the booking and the email had already gone out.
- What the code does: it falls through to 409 `not_done` "Not done. It is still waiting for you."
- Failure: that message invites a second Approve, which would then run the action twice.
- Fix: when `d` ends with `:acted` or `:clarified` and the approval is still pending, return 409 `not_done` with "Done, but the request could not be closed. Do not approve again; check Activity."

### N6. Decide pre-check refusals write no audit row
`app.py:815-826`: the `use_telegram`, `already_decided`, `edit_not_supported`, `paused` and 404 refusals return before any `_audit_web`.
- Disconnect refusals are audited (`telegram_disconnect_rejected`), and the same refusals on Telegram are audited (`owner_approve:paused`, `owner_stale_id`).
- Nothing is acted on, so this does not block. But a web attempt to decide a config draft (rule 14) leaves no trace.
- Fix: `_audit_web(tools, "web_decision_rejected", "", code, "pre-check refused", subject=f"decision on approval {aid}")` before each refusal.

### N7. Decide is open to any session, but the design says "local session"
- The lead design (line 6 and the Safety section) says the "signed-in local session counts as the owner". Plan route table 1.10 uses `require_api_session` (cookie or Bearer, also over ngrok), and the code follows the route table (`app.py:780-781`).
- "Local" probably means the local sign-in (m6-local-auth), not localhost: line 60 of the design limits "local-only" to connect and disconnect. As built, anyone holding `MONITOR_TOKEN` can approve over ngrok. That matches what `/pause` and `/audit` already allow.
- Fix: the lead confirms the intent. If it should be localhost-only, swap in `require_api_local_session` on decide.

### N8. Approval text sent to the page is not secret-redacted
`views.py:341-353`:
- These fields come straight from the approval row: `title` (`action_proposed`), `customer.subject` (raw `subj[:200]`, see `core/act.py:219-222`) and `customer.email`. They are not redacted the way audit text is.
- Failure: a customer subject like "my api key sk-..." is shown on the page as written. The same text already reaches the owner on Telegram, and `reason` goes through `safe_text`.
- Fix: wrap `title` and `subject` in `core.safety.redact_secrets` inside `approval_item`.

### N9. Stale test docstring
`tests/test_app_live.py:1270`: the docstring still says "DEFECT: src/backoffice/app.py:841-846 ... the loser gets 200". The defect is fixed: `owner_stale_id` is now checked before `after.decision` at `app.py:839`, and the test passes.
- Fix (tester): reword it as a regression test.

---

## Known, not counted
- (h) Reject with `picked_slot` while paused: `reject_approval` decides first, then the send is blocked, so the customer is never told. This is the same on Telegram and is out of scope. The web toast says only "Rejected." (`app.py:846`). When the rejection email fails for any other reason the web user is not told either; only the owner channel gets the "Please reply to them yourself" note. Consider checking the `owner_rejected` row's `reason` and adding the note to `message`.
- The handler's own audit rows carry up to about 110 characters of the owner's edit text in `input` (`core/owner_commands.py:103`, `subject=text[:120]`). This is the same as the Telegram path, and the Store redacts it. The `web_decision` row itself has no edit text.

---

## Checked and clean
- **Decide path (a)**
  - It builds `"<id> 1|2 <text>|3"` and calls `handle_owner_message`, the same `apply()` Telegram uses.
  - Only fixed-anchored regexes are checked before `_APPROVAL`, so edit text cannot be read as a different command.
  - Config drafts are refused before the handler runs (rule 14).
  - The handler's `_LOCK` serialises decisions, and `owner_stale_id` makes the losing request get 409 (test 1269).
  - The paused pre-check matches `approvals._execute`: books, reschedules and owner_task count as sending; `marks_handled` does not.
  - The audit key `telegram:web:<hex>` / `whatsapp:web:<hex>` maps to source `web`.
  - `web_decision` has subject "decision on approval N" and no edit text.
- **Guards (b)**
  - Every `/api/app/*` route uses `require_api_session`: 401 with no Basic challenge, 503 when the token is unset, 415, 413, 422 and no-store all apply.
  - The cross-site check now covers every method except GET, HEAD and OPTIONS.
  - Disconnect is local-only.
  - `/app/*` pages redirect to `/signin?next=` with a path only when it is in `NEXT_ALLOWED`. `/signin` and `/auth/login` take only whitelisted values, so there is no open redirect.
  - `/monitor` redirects only when there is a valid cookie, no `Authorization` header and the request wants HTML. Bearer and Basic callers are unchanged.
- **Secrets (c)**
  - `_telegram_block` shows only the bound owner (`stored == cfg_id`) and never the link candidate, token or code.
  - Google shows only `token_present` and the scope sets.
  - CSV output prefixes cells starting with `= + - @ \t \r` with `'`, uses RFC 4180 quoting through `csv.writer`, has no `input_id` column and contains only redacted stored text.
- **XSS (d)**
  - app.js builds every element with `textContent` (`el()`).
  - It uses no innerHTML, storage, eval or external URLs.
  - Every `href` is a constant, an integer id, a server constant `edit_url`, or the CSV link built with `encodeURIComponent`.
- **Derivation (e)**
  - Every decision literal written in the code maps as table 2.1 says.
  - The `owner_rejected:<n>` vs `:failed` suffix rule holds.
  - A `tool_error` counts as recovered only when a later `tool_call` of the same tool has the same `input_id`.
  - `tool_blocked` with paused is derived as Paused.
- **Disconnect (f)**
  - Checks run in the plan's order.
  - The env owner gives 409, and `no_other_owner` keeps the `Trust` validator satisfied.
  - It clears both `tg_owner` and `tg_link`, so an old link cannot rebind, and nulls the owner on both `tools.config` and the channel's config object. That matters because a draft apply replaces `tools.config`.
  - On restart, the protected `trust` fields come from yaml, env and kv, so the cleared owner stays cleared.
- **Copy (g)** Copy-truth table rows 1-46 are applied, apart from N1 to N3 above.
