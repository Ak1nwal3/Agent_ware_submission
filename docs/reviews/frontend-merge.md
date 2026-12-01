# Review: merge origin/frontend -> master

Reviewed: trial merge (origin/master + origin/frontend), `git diff origin/master HEAD`, skipping
`agentware_frontend.pen` and `TODO.md`. Context: docs/plans/m6-*.md and docs/reviews/m6-*.md on the branch
(not redone). Line numbers are from the trial merge tree.

Result: **1 BLOCKING, 9 NIT.** Verdict: **merge after B1** (test-only fix). The six focus areas are clean.

## Focus checks (no BLOCKING findings)

1. **Rule 14, web config writes.** `onboarding/web.py` only stages sections in kv (`onb_staged:*`). Submit
   builds one normal `ConfigDraft` (`web.py:408-455`), sends the readable summary to the owner channel
   with Yes/Cancel, and never calls `save_config` or `apply.approve`. `changes_from_sections` drops
   `PROTECTED_PATHS` and anything outside `SETUP_FIELDS` (`web.py:334-337`), so trust, autonomy, rate limit
   and disclosure can't be reached. Services go in as one change per service, and hours as one change per
   day, so the apply merges and a partial form never wipes anything. The `follow_ups.max_follow_ups` cap
   is 2 (`web.py:237`). The web Approve route refuses `config_draft` (`app.py` `_decide_sync`,
   "use_telegram"). The m6-onboarding-live B2-R2 blocker is fixed: `draft.py:_short` no longer cuts, and
   contact always lists all three fields with "none". The `/api/onboarding/*` routes need a session but
   are not local-only, which is fine because the owner still approves on Telegram.
2. **Auth.**
   - Every `/api/*` route needs a session or a Bearer token. Non-GET methods reject cross-site requests
     (`Origin`/`Sec-Fetch-Site`), need `application/json`, and cap the body at 64 KB (`app.py:84-108`).
   - The cookie is HttpOnly and SameSite=Strict. Responses are `no-store`.
   - These routes are local-only: Approve/Edit/Reject, Telegram link/confirm/test/disconnect, Google
     connect/disconnect/change, and the service switches. `_is_local_request` fails when it sees
     `X-Forwarded-For`, which ngrok always adds.
   - Pages redirect to `/signin` and use a fixed `NEXT_ALLOWED` list, so there is no open redirect.
3. **Google and Telegram secrets.**
   - The revoke sends the token only in the POST body. The log line records only the status.
   - `google_link.py` never stores or returns a token, a token path or exception text.
   - OAuth uses `InstalledAppFlow.run_local_server`, which checks state itself on a loopback redirect.
   - The Telegram link token and code are stored only as hashes. Matching is constant-time. A link
     lasts 10 minutes and locks after 10 wrong tries. A match only records a candidate that the local
     signed-in page must confirm. A `/start` payload never reaches the pipeline, the LLM or the audit
     subject.
4. **Core.** Every changed path keeps rules 1, 5, 6, 11 and 12.
   - A hold (`service_off:*`, `not_connected`) counts like a pause: mail is left unread, jobs wait, and
     nothing is dropped.
   - A calendar hold before any write becomes an owner ask (`pipeline._held_decision`, `decide.py`).
     `act_booking` still rolls back once and alerts when that fails.
   - `GuardedMail.send` now checks the pause itself, before `check_send`. Every write in every guard
     checks the pause and the switch. Stale approvals are refused before any tool call.
   - `core/safety.py`, `classify.py` and `selfcheck.py` are not touched, so no M6 trap fix is undone.
     Official traps pass.
5. **XSS.** `app.js` and `onboarding.js` have no `innerHTML`, `insertAdjacentHTML` or `eval`. All text goes
   through `el()`, which uses `textContent`. Every `href` is either a fixed path or `safeUrl()`. The CSV
   export runs `_csv_cell` on each cell.
6. **Tooling.**
   - `guard_paths.py` and `.claude/agents/*` are unchanged.
   - `.claude/settings.json` turns off Claude commit and PR attribution.
   - The new `.githooks/commit-msg` rejects `Co-Authored-By: Claude`, `Claude-Session:` and
     "Generated with Claude Code". It only works after `git config core.hooksPath .githooks`.
   - AGENTS.md and CLAUDE.md gain a rule that this policy overrides harness reminders. This is the repo
     owner's call and not a safety issue. **Lead:** once this is merged, commits made by agents must
     leave out those lines.

## BLOCKING

**B1. Two test files cannot run on Windows (our dev machine), and one test fails.**
- `tests/test_google_link.py:438`: `os.geteuid()` runs at import time, inside the `skipif` argument.
  On Windows that is an AttributeError, so the whole file fails to collect. So does
  `tests/test_m6_round1_fixes.py:12`, which imports from it.
- Effect: the Google-link and round-1 safety tests (stale approvals, service holds, pause notice) do
  not run on the machine we demo from. CLAUDE.md says no merge or milestone is done without a passing
  test run.
- Fix (tester):
  ```python
  @pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0 or os.name == "nt",
                      reason="root/Windows ignore POSIX file permissions")
  ```
  `chmod`-based read-only directories don't work on Windows, so skip only test_13 there.
- Also fix `tests/test_logout_form.py:13`. `str(p.relative_to(WEB))` gives `app\\x.html` on Windows,
  which breaks `startswith("app/")` (`test_page_counts`, 0 == 12). Use
  `p.relative_to(WEB).as_posix()`.
- Then rerun the full suite on Windows.

## NIT

1. **`src/backoffice/app.py:481` (`api_telegram_link`) and `:546` (`commit_bind`): the owner can be
   replaced from the web without telling the current owner.**
   - A local signed-in session can bind a new Telegram account while an owner is already set (from the
     web or from the yaml). `config_loader.py:33` then lets kv `tg_owner` override the yaml owner. Only
     an `owner_rebound` audit flag records it.
   - The local-only check limits this to someone at the machine who knows the token, and that person
     could edit `.env` anyway. Still, rule 9 means the old owner should hear about it.
   - Fix: when `previous` is set and differs from the new id, send "Owner changed from the web page" to
     the previous chat with `send_plain`. Or refuse to link while an owner is set (disconnect first),
     which matches how `/api/telegram/disconnect` already refuses `owner_set_in_config`.
2. **`src/backoffice/app.py:208` (`/auth/login`): no limit on wrong tries (this was already the case on
   master).**
   - Through ngrok, the session now also unlocks `/api/app/resume` and onboarding drafts.
   - Fix: a small in-memory limit of 5 failures a minute per client IP. Or refuse to start when
     `MONITOR_TOKEN` is shorter than 24 characters.
3. **`src/backoffice/app.py:222`: whether the cookie gets the `Secure` flag depends on
   `request.url.scheme`.**
   - Behind ngrok, the scheme is https only if uvicorn trusts the proxy headers. The default
     `forwarded_allow_ips=127.0.0.1` covers the ngrok agent, but nothing states this.
   - Fix: document it in README, or set `secure=True` whenever the Host is not localhost.
4. **The session cannot be revoked.** It is an HMAC of a timestamp, so logging out only deletes the
   cookie. A copied cookie stays valid for 12 h. This was already the case. Fix: changing `MONITOR_TOKEN`
   revokes every session, so say so in SAFETY.md.
5. **`src/backoffice/tools/google_auth.py:71, 89, 273`: the token file is written with default
   permissions.** Fix: `os.chmod(token_file, 0o600)` after writing. It does nothing on Windows and
   costs nothing.
6. **`src/backoffice/tools/pause_guard.py:13` (`_booking_confirmed`): a send clears rollback rights for
   every booking, not just its own.**
   - Any successful send clears `_created` on all calendars that share the store. Say a web Approve and
     a poll run at the same time while the agent is paused. A rollback can then hit the pause check and
     end in the "could not be cancelled, please remove it" alert.
   - The owner is alerted, so nothing is silent and this is not a half-send. Fix: discard only the
     event id of the booking whose confirmation was just sent.
7. **`src/backoffice/app.py:237` (`auth_google_connect`): a plain connect writes no audit row.** Only
   reconnect writes one. This was already the case. Fix: call `_audit_web(..., "google_connect_started",
   ...)` on that path too (rule 10).
8. **`src/backoffice/onboarding/web.py:458` (`submit_status`): a GET clears the staged sections.** The
   write is harmless and idempotent, but GET should not change state. Fix: clear them when the approval
   is applied, or on the next PUT/submit.
9. **`.githooks/commit-msg` only works once each clone sets `core.hooksPath`.** Fix: add the one-line
   `git config` step to README's setup section (docs-writer).

Not checked: `agentware_frontend.pen`, `TODO.md`, the visual CSS/HTML layout, and `monitor/views.py`
beyond the secret-leak and CSV checks. I did not run the suite myself; I used the lead's trial result.
