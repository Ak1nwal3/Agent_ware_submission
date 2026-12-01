# Plan: Sign in with Google (local only), replacing the MONITOR_TOKEN password form

Source: owner-approved plan (1 Dec). Decisions kept exactly:
- **Local only.** Sign-in works in a browser on the agent's machine (127.0.0.1:8000), reusing the desktop
  `InstalledAppFlow.run_local_server` flow. No Google Cloud change. Through ngrok the button is refused.
- **First sign-in claims ownership.** After that only that email can sign in. Another account is refused and
  its token discarded; it never replaces the linked account.
- **MONITOR_TOKEN stays only as optional Bearer/Basic for scripts** on `/audit`, `/pause`, `/resume`, `/api/*`.
  It is no longer a browser password and no longer the session signing key.

Spec/rules: AGENTS.md rules 9, 13, 14 (config is untouched here; nothing from sign-in touches config). No spec
section changes. Contract changes: none (comment-only kv docs in `contracts/db.py`, done: `owner_google_email`,
`session_key`). Reuses plans m6-local-auth and m6-google-link.

## Pinned interface (integrations-builder <-> runtime-builder)

Module `backoffice.tools.google_auth` (integrations-builder). All strings are fixed messages; no token, path or
exception text ever appears in a state, log or audit.

```python
def signin_in_background(owner_email: str | None) -> dict
def signin_status() -> dict
def signin_reset() -> None
```
- `owner_email`: the value of store kv `owner_google_email`, passed by app.py as `kv or None` (lowercased, empty
  string treated as None). `None` = unclaimed: any account may claim. google_auth never reads the store.
- Both functions return the same dict: `{"state": S, "email": str, "message": str}`.
  `S` is one of `idle | pending | signed_in | wrong_account | partial | cancelled | error`.
  `email` is the lowercase account email only when `S == "signed_in"`, else `""`. It is the only place the
  address is exposed; `wrong_account` never carries the other account's address.
- `signin_in_background` starts a daemon thread and returns at once with `pending` (or `error` for a missing
  credentials file / `GOOGLE_TOKEN_FILE`, same checks as `_precheck_locked`). Single flight: if a signin or any
  connect/reconnect/change flow is already running it returns the current snapshot without a second consent
  (state `pending` for a signin, `error` "busy" if it was a connect flow).
- The signin state is separate from the connect `_state`; `connect_status()` is unchanged.
- Thread flow: consent with `prompt="select_account"` (add `PROMPT_SIGNIN`), via a NEW helper that does NOT write
  the token (do not call `get_credentials(prompt=...)`, which writes first). Then:
  1. scopes not all four -> `partial`, nothing written, nothing revoked-by-file.
  2. read the account email with the new credentials (Gmail `users.getProfile`, `me`), lowercase it.
  3. `owner_email` set and email differs -> revoke the NEW credentials' token with `_post_revoke`, write nothing,
     state `wrong_account`. The existing token file is untouched.
  4. else (unclaimed, or same email) write the token to `GOOGLE_TOKEN_FILE`, then call the hook
     `_on_connected("signin")` (same `set_on_connected` hook, exceptions swallowed and logged by type only,
     called BEFORE the state flips, same as `_run_connect`), then set `signed_in` with `email`.
  5. user closed or denied the consent screen, or the 300 s timeout -> `cancelled`. Any other exception -> `error`.
- `signin_reset()` sets state back to `idle`. Runtime calls it after it consumed a result.
- Hook kinds are now `"connect" | "reconnect" | "change" | "signin"`. `monitor/google_link.on_connected` needs no
  change: `"signin"` falls in the non-"change" branch of `is_change` (cleanup only if old and new differ, which the
  owner check makes rare).
- Owner email into runtime: only through the return value (`email`) and the kv; the hook receives no email.

Runtime side (app.py), using the above:
- `POST /auth/google/signin` -> `signin_in_background(kv_get("owner_google_email") or None)`; returns
  `{"state": "pending", ...}` with `202`.
- `GET /auth/google/signin/status` -> `signin_status()`; on `signed_in` it also applies the owner/session rules below.

## Acceptance criteria (tester turns these into tests)

Sign-in route and ownership
1. `POST /auth/google/signin` from a local request starts `signin_in_background` with `None` when kv
   `owner_google_email` is empty, and with the stored email when set; it answers `202 {"state":"pending"}`.
2. It needs no session, but a non-local request (non-loopback client, non-localhost Host, or any
   `X-Forwarded-*`/`Forwarded` header) gets 403 and never starts a flow.
3. A cross-site POST (`Sec-Fetch-Site: cross-site` or foreign Origin) gets 403 and never starts a flow.
4. The POST sets cookie `bo_signin=<nonce>`: random, 10 min, httponly, samesite strict, `secure` on https.
5. First sign-in: status returns `signed_in`, kv `owner_google_email` becomes the lowercase email, `bo_session`
   cookie is set, response is `{"state":"signed_in","next":<safe path>}`.
6. Same owner signing in again gets a session; kv `owner_google_email` is unchanged.
7. A different account: google_auth returns `wrong_account`; no session cookie, kv unchanged, token file
   unchanged, the new token was revoked (google_auth test with mocked `_post_revoke`; token not written).
   Runtime double check: if status ever reports `signed_in` with an email different from a set owner, no session
   is issued and the state returned is `wrong_account`.
8. `partial`, `cancelled`, `error`, `pending` are returned as-is with no session and no owner claim.
9. Status polled without the `bo_signin` cookie, or with a wrong or expired nonce, returns 403 (or `idle`) and
   issues no session even when google_auth holds `signed_in`.
10. The nonce works once: after a session is issued the same cookie polled again gets no session; google_auth
    `signin_reset()` was called.
11. The status route is also local-only (403 for non-local requests).
12. `signed_in` triggers the `on_connected` hook once with kind `"signin"` (auto-link: `rebuild_google`, kv
    `google_account` and `google_account_last` set), before the page sees `signed_in`.
13. No token, token path, `session_key` or exception text appears in any response, audit row or log line.

Sessions and authorization
14. Session key: 32 random bytes (hex) in kv `session_key`, created on first use, reused after restart (a cookie
    minted before a new `SqliteStore` on the same DB still validates). Same 12 h age check as before.
15. A cookie signed with `MONITOR_TOKEN` (old scheme) or with any other key is rejected; browsers go to `/signin`.
16. `POST /auth/login` is gone (404 or 405). `/signup` redirects (303) to `/signin`. `/signup` is removed from
    `NEXT_ALLOWED`; `require_local_session` and `require_signup_page_session` redirect to `/signin`.
17. Bearer and Basic work only when `MONITOR_TOKEN` is set, on `/audit`, `/pause`, `/resume`, `/api/*`. With it
    unset they are rejected (401), and cookie sessions still work. No browser route returns the 503
    "MONITOR_TOKEN not configured" any more. A wrong Bearer is 401.
18. `/monitor` and `/app/*` redirect a browser without a session to `/signin` (303); a valid session still sends
    `/monitor` to `/app/dashboard`.
19. Logout still clears `bo_session`; signing in again works.

Account changes inside the app
20. A signed-in `connect`, `reconnect` or `change` that ends on a different non-empty account moves kv
    `owner_google_email` to it (done in `_google_hook`, not by the browser). `disconnect` keeps
    `owner_google_email`, so a later sign-in is still restricted to the owner. An empty email never overwrites it.

Pages
21. `signin.html` has one "Continue with Google" button (no password field), text for pending, wrong account
    ("use the Google account that owns this agent"), missing permissions (partial), cancelled, error, and a
    non-local refusal ("sign in on the agent's computer"). `auth.js` POSTs, polls the status route about every
    1.5 s, stops on a terminal state, and redirects to `next` only when it is in `NEXT_ALLOWED`.
22. `signup.html` is no longer a standalone sign-in step: either removed or only a redirect stub. Nothing links
    to `/signup` except through the redirect.

Regression
23. Existing tests that log in with the token (`test_local_auth.py`, `test_m2_monitor_auth.py`, `test_app_live.py`,
    `test_google_link.py`, `fakes.py` helpers) are updated to mint a session through the new path or a helper.
24. Full suite green: `$env:PYTHONPATH="src;."; python -m pytest -q`, official traps still 20/20.

## Files by owner

### integrations-builder: `src/backoffice/tools/google_auth.py` only
- Add `PROMPT_SIGNIN = "select_account"`, the signin state dict, `signin_in_background`, `signin_status`,
  `signin_reset`, a consent helper that returns credentials without writing, and the thread flow above. Reuse
  `_precheck_locked`, `_post_revoke`, `_on_connected`, `_log`, `SCOPES`, `_CONNECT_TIMEOUT_SECONDS`.
- Keep `get_credentials`, `connect_in_background`, `reconnect_in_background`, `change_account_in_background`,
  `disconnect` behaviour unchanged.
- Fixed messages only for: wrong account, partial (reuse `_MSG_PARTIAL`), cancelled, error (reuse `_MSG_FAILED`).
- Done: criteria 7 (google_auth half), 8, 12 (hook call) pass against mocks; no live Google call in tests.

### runtime-builder: `src/backoffice/app.py`, `monitor/` (incl. `web/signin.html`, `web/signup.html`, `web/auth.js`), `store/`
- Session: `_session_key()` from kv `session_key` (create with `secrets.token_hex(32)` if missing); `_sig`,
  `_make_session`, `_valid_session` use it. Remove the `MONITOR_TOKEN` dependence there and in `/monitor`.
- `_authorize`: cookie via session key; Bearer/Basic only if `MONITOR_TOKEN` is set; drop the 503; keep the
  cross-site check and the HTML redirect to `/signin`.
- Remove `POST /auth/login` and the `_safe_next` default of `/monitor` stays as is. Add the two `/auth/google/signin*`
  routes (nonce store in memory: dict nonce -> expiry, single use, pruned on use; cookie `bo_signin`).
  Both routes are guarded by `_is_local_request` and `_cross_site` (POST), not by a session.
- `_google_hook(kind)`: for kinds `connect|reconnect|change` set `owner_google_email` to the new account (from
  `google_account` kv after `on_connected`) when non-empty. For `signin` do nothing extra (the status route claims).
- `/signup` -> 303 to `/signin`; remove `/signup` from `NEXT_ALLOWED`.
- Audit each sign-in outcome with `_audit_web` (state only, never the token; the owner's own address is allowed).
- Done: criteria 1-6, 8-22.

### tester: `tests/`
- Update the listed token-login tests and `fakes.py` helper (a `login_session(client)` helper that sets the key
  and mints a cookie). New tests for criteria 1-22 with `google_auth` fully mocked (monkeypatch
  `signin_in_background`/`signin_status`/`signin_reset`; plus unit tests of the google_auth thread with a fake
  flow object). Run the full suite and the official traps.

### docs-writer
- README: replace "enter MONITOR_TOKEN" with "Continue with Google on the agent's computer; the first account
  becomes the owner"; MONITOR_TOKEN is optional script access only. `.env.example` MONITOR_TOKEN comment. TODO.md
  items 23, 66-69, 167, 279. Note that ngrok sign-in is not supported.

## Edge cases and notes
- Rule 3/14: nothing from an email, photo or transcript can reach these routes; sign-in never writes config.
- Rule 13: `session_key` and tokens are never printed; `owner_google_email` is an address, fine to show.
- Forgery: with no `MONITOR_TOKEN` and a random per-install key in the DB, a cookie can only be minted by this
  process after a nonce-bound `signed_in`.
- Race: signed_in is global in google_auth while the browser may close before polling; the token is then written
  but no session issued. The next sign-in (same owner or still unclaimed) just works. Acceptable.
- The Gmail profile call needs the `gmail.modify` scope already requested; no `openid`/`email` scope is added.
- Not in scope: ngrok sign-in (needs a Web OAuth client + callback), multiple users, login rate limit.
- Order: integrations-builder + runtime-builder in parallel -> tester -> reviewer (session forgery, nonce
  binding, wrong-account path not overwriting the token, local-only enforcement, token leaks) -> docs-writer.
