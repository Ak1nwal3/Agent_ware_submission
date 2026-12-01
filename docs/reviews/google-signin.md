# Review: google-signin

Scope: uncommitted diff (app.py, google_auth.py, contracts/db.py comments, monitor/web signin/signup/auth.js, tests).
Plan: docs/plans/google-signin.md. Suite reported by lead: 1935 passed, 1 skipped, 1 xfailed.

Checked OK:
- Session key: `secrets.token_hex(32)` in kv `session_key`, created under a lock, never returned, logged or audited.
  Cookies signed with MONITOR_TOKEN or another key fail the HMAC check (tested). Flags are httponly,
  samesite strict, and secure on https.
- Bearer/Basic only work when MONITOR_TOKEN is set (`token and got and compare_digest`). No 503 is left, and no
  route is open without MONITOR_TOKEN: every route still needs a session or the token.
- The sign-in routes use `_is_local_request` (loopback client, localhost Host, no X-Forwarded-*/Forwarded). POST
  also has the cross-site check. The status GET is protected by the SameSite=strict nonce cookie.
- Wrong account in the thread: refresh or access token revoked, nothing written, linked token untouched (tested).
- No token, path or exception text in responses, audit rows or logs (type names only). The email is not in any
  response or audit reason.
- `_google_hook` moves `owner_google_email` only for connect/reconnect/change, and only to a non-empty
  `google_account`. Disconnect keeps it. The routes that start those flows need a session.
- Tests: the deleted password-login tests were replaced by tests for the new path (nonce, single use, old-key
  cookie rejected, Bearer only with the token set, signup redirect). The 503 tests became 401 tests. I found
  none that were weakened for behaviour that still applies.

## BLOCKING

1. src/backoffice/tools/google_auth.py:175-177, 221-223, 289-291, 307-309: the connect, reconnect, change and
   disconnect flows don't check whether a sign-in is pending. Single flight only works in one direction
   (signin_in_background checks `_state`, but the connect flows never check `_signin`). Example: the owner
   (A) has a session in tab 1 and runs "change account" to B while a sign-in started in tab 2 is still waiting.
   The change finishes first and `_google_hook` moves the owner to B. Then the sign-in thread finishes for A.
   It compares against the owner it captured at start (A), so it writes A's token over B's and runs the
   `"signin"` hook, which relinks A. The runtime double check at app.py:273 then reports `wrong_account`.
   Result: no session, but the token file and `google_account` say A while the owner is B. That is a silent
   account switch. Disconnect has the same race: it deletes the token, then the sign-in writes it back.
   Plan criterion 7 says the token file is unchanged on a wrong account, and the plan's single-flight rule
   says no second consent. Both are broken here.
   Fix: in `connect_in_background`, `reconnect_in_background`, `change_account_in_background` and `disconnect`,
   also return busy when `_signin["state"] == "pending"`. For example, change the guard to
   `if _state["state"] == "running" or _signin["state"] == "pending":` and return `{"state": "error",
   "message": _MSG_BUSY}` (or the running snapshot). Add one test: a connect while a sign-in is pending
   starts no thread.

## NIT

1. app.py:246-249: the nonce is not bound to the flow. Any local POST, including one made while another
   sign-in is pending, gets a valid nonce, and whichever poll comes first consumes `signed_in`. The route is
   local-only and SameSite strict, so the risk is limited to a local process. Optional fix: save the nonce in
   google_auth's signin state (or a flow id) and only issue a session to the nonce that started the flow.
2. app.py:246 + plan "first sign-in claims": on an install that already has a linked `google_account` and an
   empty `owner_google_email`, any local Google account can claim ownership, and its token replaces the
   business link. Cheap fix: treat `owner_google_email or google_account` as the owner when the owner is empty.
   This follows from a plan decision, so it is the lead's call.
3. app.py:279-283: two concurrent polls with different valid nonces can both get a session before the
   `signin_reset()`. Both come from local tabs, so the impact is low. Fix: do the pop + state check under
   `_nonce_lock` and test the reset.
4. auth.js render(): `idle` is treated as pending. If another tab already consumed the result, this tab polls
   every 1.5 s until the 10-minute nonce expires. Fix: treat `idle` after the first pending as terminal and
   show "Try again".
5. app.py:437-441: `signin_page` still replaces `name="next" value=""`, but signin.html no longer has that
   field. This is dead code. Remove it (auth.js reads `next` from location.search).
