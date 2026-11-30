# Plan: m6-local-auth (local sign-in with MONITOR_TOKEN and a "Connect Google" button)

Approved design: `/home/rbj/.claude/plans/radiant-skipping-newt-of-faa9d95e-0f7b-4276-b028-6c98733eb038.md`. Follow it.
Closes: `TODO.md` section 2 (Web auth) and the copy findings B1 and B2 in `docs/reviews/m6-landing.md`.

## Contract changes
None. This task changes no file in `src/backoffice/contracts/`. It adds no env variable. It uses `MONITOR_TOKEN`, `GOOGLE_CREDENTIALS_FILE` and `GOOGLE_TOKEN_FILE`.

## Goal
The project runs on the judge's own computer. The browser and the server are on the same machine. Thus:
1. The owner signs in to the monitor with a form (a session cookie) in place of the browser Basic prompt.
2. The owner connects the business Google account from the Sign up page. The server starts the existing `InstalledAppFlow.run_local_server` flow on the same machine.

Out of scope: multi-user accounts, Google as the login identity, deployment, web onboarding, a new monitor design, changes to the Twilio or Telegram webhooks.

## State of the repo (checked)
- `app.py`: `require_token` (Bearer or Basic, 503 if unset, cross-site POST check). Page routes `/`, `/signin`, `/signup`, `/onboarding*`, `/app*` are public static pages. The `/assets` mount is last.
- `signin.html` and `signup.html`: the Google button is `<a href="#" data-todo="connect-auth">`. No form, no script.
- `tools/google_auth.py`: `get_credentials()` blocks while the consent runs. `_saved_scopes()` reads only the scope list. `SCOPES` = Gmail, Calendar, Docs, Sheets. The module calls `load_dotenv` at import. Do not add more import-time work.
- In `index.html`, B1 (pause sentence) and the line "Fill in a form" are already fixed. B2 rows still open: `signin.html:27-28`, `signup.html:27-28`, `index.html:59`, `index.html:152`.

## Files and owners

| File | Owner | Action |
| --- | --- | --- |
| `src/backoffice/app.py` | runtime-builder | add session helpers, auth routes, extend `require_token`, redirect rule, Sign out button on `/monitor` |
| `src/backoffice/monitor/web/signin.html` | runtime-builder | token form in place of the Google button |
| `src/backoffice/monitor/web/signup.html` | runtime-builder | "Connect Google" form and status area |
| `src/backoffice/monitor/web/auth.js` | runtime-builder | create: poll status, show states (same origin, no inline script) |
| `src/backoffice/monitor/web/styles.css` | runtime-builder | small additions: form field, error line, status states |
| `src/backoffice/monitor/web/index.html` | runtime-builder | copy fixes only, after lead approval |
| `src/backoffice/tools/google_auth.py` | integrations-builder | add `is_connected()`, `connect_in_background()`, `connect_status()`; optional `timeout_seconds` argument |
| `tests/test_local_auth.py` | tester | create |
| `tests/test_landing.py` | tester | update criteria 15 and 16 and the page set (see "Test updates") |
| `docs/reviews/m6-local-auth.md` | reviewer | create |
| `TODO.md`, judge setup notes (README section) | docs-writer | tick section 2; add the setup steps |

`guard_paths.py` already allows these paths. If the guard blocks a path, stop and report. Do not work around it.

## Route table

| Method | Path | Guard | Success | Failure |
| --- | --- | --- | --- | --- |
| POST | `/auth/login` | token configured; cross-site check | 303 to `next` (default `/monitor`) with `Set-Cookie` | unset token 503; cross-site 403; wrong token 303 to `/signin?error=1#error` (no cookie) |
| POST | `/auth/logout` | cross-site check only | 303 to `/signin`, cookie cleared (`Max-Age=0`) | cross-site 403 |
| POST | `/auth/google/connect` | token configured; cross-site; local request; valid session or header | JSON `{"state": ...}` status 202; with `Accept: text/html` 303 to `/signup#status` | 503 / 403 / 403 / 401 (303 to `/signin?next=/signup` for a browser, see redirect rule) |
| GET | `/auth/google/status` | same as connect (no cross-site check, GET) | JSON `{"state": "idle\|running\|connected\|error", "message": str}` | 503 / 403 / 401 |
| GET | `/monitor` | `require_token` plus redirect rule | unchanged page | see below |
| GET | `/audit`, POST `/pause`, `/resume` | `require_token` | unchanged | 401 as before (never redirect) |
| POST | `WEBHOOK_PATH`, `/webhooks/telegram` | signature / secret | unchanged | unchanged |

`/auth/*` paths do not collide with any existing path. Add them before the `/assets` mount.

### Redirect rule (browser only)
For `GET /monitor` and for `POST /auth/google/connect`, redirect to the sign-in page when ALL are true:
1. `MONITOR_TOKEN` is set.
2. The request has no valid cookie.
3. The request has no `Authorization` header.
4. `Accept` contains `text/html`.

Use `HTTPException(303, headers={"Location": ...})` from the dependency. The location is `/signin` for `/monitor` and `/signin?next=/signup` for connect. In every other case the answer is 401 with `WWW-Authenticate` as today. A wrong `Authorization` header gives 401, not a redirect. `MONITOR_TOKEN` unset gives 503, never a redirect.

`next` is checked against the list `("/monitor", "/signup")`. Any other value becomes `/monitor`. This stops an open redirect.

## Cookie format and checks
- Name: `bo_session`.
- Value: `<ts>.<sig>`. `ts` = integer Unix seconds from `time.time()`. `sig` = hex `hmac_sha256(key=MONITOR_TOKEN, msg="session:" + ts)`.
- Use wall-clock `time.time()`. Do not use the demo `Clock`. Demo mode speeds up the app clock and must not shorten a session.
- Flags: `HttpOnly`, `SameSite=Strict`, `Path=/`, `Max-Age=43200` (12 h). Add `Secure` only if `request.url.scheme == "https"`. Do not trust `X-Forwarded-Proto`.
- Checks (all must pass): exactly two parts; `ts` is digits; `sig` equals the expected value by `hmac.compare_digest`; `0 <= now - ts <= 43200` (a future `ts` is invalid, allow 60 s of skew). Any error means "no cookie". Never raise.
- A new `MONITOR_TOKEN` invalidates all sessions (the key changes).
- Login compares the form field `token` with `hmac.compare_digest` on bytes. Do not log the field. Do not echo it. Do not put it in a redirect URL.
- `require_token` order: token set (else 503) -> POST cross-site check (existing code, unchanged) -> `Authorization` header (existing code, unchanged) -> cookie. Either a valid header or a valid cookie passes. `tests/test_m2_monitor_auth.py` must pass without edits.

## Connect guard (loopback plus session)
A request is "local" only if ALL are true:
1. `request.client.host` is `127.0.0.1` or `::1`.
2. The `Host` header hostname is `localhost`, `127.0.0.1` or `::1`. This also blocks DNS rebinding.
3. No `X-Forwarded-For`, `X-Forwarded-Host` or `Forwarded` header is present. A tunnel (ngrok) connects from loopback, so check 1 alone is not enough. A tunnel adds a forwarded header and a foreign `Host`.

Use one helper `_is_local_request(request)`. Apply it to `connect` and `status` before the session check. A non-local request gets 403 with a short fixed text and no detail.

## Google helpers (`tools/google_auth.py`)
Keep `get_credentials()` behaviour. Add:

| Function | Behaviour |
| --- | --- |
| `is_connected() -> bool` | `set(SCOPES) <= _saved_scopes(GOOGLE_TOKEN_FILE)`. False if the env var is unset. Never raises. |
| `connect_in_background() -> dict` | Returns the status snapshot (same shape as `connect_status()`). See rules below. |
| `connect_status() -> dict` | `{"state": "idle\|running\|connected\|error", "message": str}`. `connected` comes from `is_connected()` when no run is active. |

Rules for `connect_in_background`:
1. A module lock and a module state guard "one run at a time". A second call while `running` starts no thread and returns `running`.
2. If `is_connected()` is true, start nothing and return `connected`.
3. If `GOOGLE_CREDENTIALS_FILE` is unset or the file does not exist, set `error` with the fixed message "Google credentials file not found. Save it as secrets/credentials.json and set GOOGLE_CREDENTIALS_FILE." Start no thread. If `GOOGLE_TOKEN_FILE` is unset, set `error` with a fixed message.
4. Otherwise start one `daemon=True` thread that calls `get_credentials()`. On return, check `is_connected()`: set `connected`, or set `error` "Not all access was allowed. Allow all four on the Google screen and try again."
5. Any exception (consent cancelled, timeout, network): set `error` "Google consent did not finish. Try again." Log only the exception class name. Never use `str(exc)`, never log token or client-secret content.
6. `get_credentials` has no timeout, so a closed browser tab blocks the thread. Add an optional argument `timeout_seconds=None` that passes to `run_local_server(port=0, timeout_seconds=...)`. `connect_in_background` passes 300. The builder checks that the installed `google-auth-oauthlib` accepts `timeout_seconds`. If not, the builder stops and reports.
7. Messages are fixed strings. State and messages hold no path, token or client id.

`app.py` calls only these three functions. It never reads the token file.

## Pages (runtime-builder)
- `signin.html`: one `<form method="post" action="/auth/login">`, a labelled password input `name="token"` with `autocomplete="current-password"`, a hidden `next` input (value from the query, checked on the server), a submit button, and an error line `<p id="error" class="err" role="alert">` hidden by default and shown by CSS `:target`. No JavaScript is needed. The page text must not contain the strings `MONITOR_TOKEN`, `TWILIO_AUTH_TOKEN`, `OPENAI_API_KEY` or `sk-` (`tests/test_landing.py`, criterion 18). Write "monitor token".
- `signup.html`: `<form method="post" action="/auth/google/connect">` with one button. A status area `id="status"` with `aria-live="polite"`. `auth.js` loads on this page only. It calls `GET /auth/google/status` on load and every 2 s while `running`. On 401 it shows a "Sign in first" link to `/signin?next=/signup`. On 403 it shows "Open this page on the computer that runs the agent." The JS intercepts the form with `fetch` (`Accept: application/json`). Without JS the form still works through the 303 path.
- `auth.js` uses `textContent` only (never `innerHTML`). It loads no external resource. It writes no token to storage.
- Keep the Pen layout, tokens and classes. Add only the small styles listed above.
- After a successful connect, the page tells the owner to restart the agent so it can use Sheets and Docs. The running toolbox is built at startup (`build_toolbox`, `_build_sheets_or_null`, `_build_docs_or_none`) and does not reload the token.
- `/monitor` gets a form `POST /auth/logout` with a "Sign out" button. Escape all text as now.

## Copy fixes (B1 and B2) - NEEDS LEAD APPROVAL
Plan m6-landing rule 12 froze the Pen copy. The lead approves each line. The builder does not edit these lines until the lead says yes.

| File | Now | Proposed |
| --- | --- | --- |
| B1 | Already fixed in `index.html:115` ("... stops everything the agent sends to customers."). | No change. Optional: `index.html:134` "A Pause button that stops outgoing customer actions". |
| `signin.html` intro | "Use the Google account for Glow Studio Lagos." | "Enter the monitor token from your setup file." |
| `signin.html` button | "Continue with Google" | "Sign in" |
| `signin.html` note (line 27) | "You can untick any of the three ..." | "The token is set in the .env file on the computer that runs the agent." |
| `signin.html` only-line (line 28) | "This page is for the business owner." | "Only the business owner can open the dashboard." |
| `signup.html` tab and h1 | "Create account" / "Create your owner account" | "Connect Google" / "Connect Google" |
| `signup.html` intro | "Use the Google account you want to run the agent from." | "Let the agent use the business Google account for Gmail, Calendar, Sheets and Docs." |
| `signup.html` button | "Sign up with Google" | "Connect Google" |
| `signup.html` note (line 27) | "You can untick any of the three ..." | "Google lists each access on its own screen. Gmail and Calendar are required. Sheets and Docs add records and notes." |
| `signup.html` only-line (line 28) | "This page is for the business owner." | "This button works only on the computer that runs the agent." |
| `signup.html` success text | none | "Connected. Restart the agent to use Sheets and Docs." |
| `index.html:59` | "... You choose which Google access to allow." | Delete the second sentence. |
| `index.html:152` | "Sign in with Google, then answer six short steps. You review ..." | "Connect Google, then answer six short steps. You review a plain summary before anything is saved." Keep "six short steps" and the six chips (`test_landing_setup_steps_are_six`). |

The `.sample` label "Design sample data" in the auth header is no longer true for the sign-in and sign-up pages (they now work). Proposal: remove it from those two pages. Needs lead approval. `test_landing` requires it only on `index.html`.

## Test updates (`tests/test_landing.py`)
- `PAGES` and the generic tests stay for the three pages.
- Criterion 15 (`test_google_button_placeholder`): remove. Replace with: `signin.html` has one form with `action="/auth/login"`, `method="post"`, one password input, and a label. `signup.html` has one form with `action="/auth/google/connect"`. Neither page has `data-todo="connect-auth"` or `href="#"` on a Google link.
- Criterion 16 (`test_no_form_action_and_no_cookie`): a form with an action is now allowed on the two auth pages only (the action must be one of the two paths above). `GET` of any page and `/assets/*` still sets no cookie. `index.html` has no form.
- `test_internal_links_resolve`: `/monitor` stays 401 for a request with no `Accept: text/html` (the TestClient default is `*/*`). Keep as is.
- Criterion 12 (scripts): `signup.html` may load `/assets/auth.js` (same origin). Other pages load no script.
- `test_no_external_urls`, `test_no_secrets`, headings, labels: they must still pass on the new pages.

## Edge cases
1. `MONITOR_TOKEN` unset: login, connect and status return 503. `/monitor` returns 503. No redirect. Pages still return 200.
2. Tunnel or non-loopback client: connect and status return 403 (see guard). A visitor through ngrok can still use the sign-in form and the monitor with the token, as today. Only the Google consent is blocked.
3. Concurrent connect: the second call returns `running` and starts no thread (also for two parallel HTTP requests).
4. `GOOGLE_CREDENTIALS_FILE` missing: state `error`, fixed message, no thread, no traceback in the response.
5. Consent cancelled or timed out: state `error`, "Try again" works (a new run may start after `error`).
6. Partial consent (fewer scopes): state `error` with the fixed "Not all access was allowed" message.
7. Token never logged: the login field, the cookie value, the token file and the credentials file are never printed, logged, audited or put in a response body or URL. Failed login adds no audit row and no log line with the input.
8. Tampered, expired, future-dated or malformed cookie: treated as no cookie (401 or redirect). No 500.
9. Cross-site POST (`Origin` mismatch or `Sec-Fetch-Site: cross-site`) on login, logout and connect: 403, no state change, no cookie.
10. Brute force on login: no lockout in this task (see open questions).
11. `next` with an external URL or protocol-relative URL (`//evil.example`): ignored, redirect to `/monitor`.
12. Logout clears only the cookie. A valid `Authorization` header still works after logout (API callers).
13. Pause flag (rule 12): login, logout and connect are not outgoing actions. The pause flag does not affect them. `/pause` and `/resume` stay behind `require_token`.

## Safety rules
- Rule 9 stays true: only the owner channel gives agent commands. The cookie gives access to the monitor, not to the owner channel.
- Rule 12 stays true: `/pause` and `/resume` still need a valid credential. No new route sends mail or messages.
- Rule 13 stays true: secrets stay in `.env` and `secrets/`. No secret in a page, a response, a log or an audit row.
- Rule 15 stays true: the Twilio and Telegram webhook routes and their checks are not edited. They do not use the cookie. Add no cookie path to them.
- Rule 14 is not affected: this task changes no business config.
- Rule 3: no page shows email content or user input. The `next` value and the status message are not reflected into HTML by the server. `auth.js` uses `textContent`.

## Acceptance criteria
The tester turns each item into a test in `tests/test_local_auth.py`. Use `make_app_client` from `tests/fakes.py`. Mock `google_auth.get_credentials` and the thread start. No browser, no network. For criteria 17 to 22 create the client with `base_url="http://localhost"` and `client=("127.0.0.1", 50000)` (the default TestClient host is `testserver`/`testclient`). Use `follow_redirects=False`.

1. `POST /auth/login` with the right `token` returns 303 to `/monitor` and sets `bo_session`.
2. The cookie has `HttpOnly`, `SameSite=Strict`, `Path=/`, `Max-Age=43200`, and no `Secure` flag over `http`.
3. A request with that cookie gets 200 from `GET /monitor`, `GET /audit`, `POST /pause`, `POST /resume`.
4. A wrong token returns 303 to `/signin?error=1#error`, sets no cookie, and the response body and headers do not contain the sent value.
5. With `MONITOR_TOKEN` unset (and with an empty value), `POST /auth/login`, `POST /auth/google/connect` and `GET /auth/google/status` return 503, even with a cookie or a header.
6. A cookie with a changed signature, a changed timestamp, a missing part, non-digit timestamp, an age over 12 h (use a patched `time.time`), or a future timestamp is rejected: `/audit` returns 401.
7. A cookie signed with an old `MONITOR_TOKEN` is rejected after the token changes.
8. A valid Bearer or Basic header still works with no cookie. A wrong header with a valid cookie still follows the rule "either passes": the cookie passes. (State this in the test name.)
9. A cross-site `POST /auth/login`, `/auth/logout` and `/auth/google/connect` (`Origin: https://evil.example` and `Sec-Fetch-Site: cross-site`) return 403. No cookie is set and the connect function is not called.
10. `GET /monitor` with `Accept: text/html`, no cookie and no header returns 303 with `Location: /signin`.
11. `GET /monitor` with `Accept: application/json` or `*/*`, no cookie, returns 401 with `WWW-Authenticate`. `GET /audit` with `Accept: text/html` and no cookie returns 401 (no redirect). A wrong `Authorization` header with `Accept: text/html` returns 401.
12. `POST /auth/login` with `next=/signup` redirects to `/signup`. With `next=https://evil.example`, `next=//evil.example` or `next=/audit` it redirects to `/monitor`.
13. `POST /auth/logout` returns 303 to `/signin` and a `Set-Cookie` that clears `bo_session` (`Max-Age=0`). After the clear, the old cookie is not re-used by the test client and `/monitor` redirects.
14. `GET /monitor` (signed in) contains a form that posts to `/auth/logout`. All dynamic text is still escaped (re-run the script-injection check from `test_m2_monitor_auth.py`).
15. `GET /signin` still returns 200 with no cookie set. `GET /signup` still returns 200 with no cookie set, with `MONITOR_TOKEN` set and unset.
16. `tests/test_m2_monitor_auth.py` passes unchanged.
17. `POST /auth/google/connect` from a local request with a valid cookie returns 202 JSON with `state` `running` and calls the background helper once.
18. The same request with no cookie and no header returns 401 (JSON caller) and 303 to `/signin?next=/signup` (`Accept: text/html`). The helper is not called.
19. The same request with a valid cookie from `client=("203.0.113.9", 1)` returns 403. The helper is not called.
20. The same request from loopback but with `Host: abc.ngrok-free.app` returns 403. With `X-Forwarded-For: 1.2.3.4` it returns 403. With a `Forwarded` header it returns 403. With `Host: 127.0.0.1:8000` and with `Host: localhost:8000` it passes the guard.
21. `GET /auth/google/status` applies the same guard: 403 for a non-local request, 401 without a session, 200 for a local signed-in request.
22. Status returns each state with a fixed message: `idle` (no token file), `running` (thread alive), `connected` (token file lists all four scopes), `error` (credentials file missing; consent exception; scopes missing after the run). The response never holds a path, an exception text, a token or a client id (assert against sentinel strings put in the mocked exception and in the token file).
23. Unit tests for the helpers (`tools/google_auth.py`, mocked): two quick calls start one thread; `is_connected()` is true only for a superset of `SCOPES`; it is false when `GOOGLE_TOKEN_FILE` is unset; a cancelled consent (mocked exception) gives `error` and a later call may start a new run; with `connected` true no thread starts; a missing credentials file starts no thread; `get_credentials` receives a timeout of 300 s.
24. No response (any `/auth/*` route, any page) and no captured log line contains `MONITOR_TOKEN`'s value, the sent form value, the cookie value (except in `Set-Cookie`), or a secret-like sentinel from the mocked token file. Use `caplog` and `capsys`.
25. `signin.html` and `signup.html` follow the page tests: one `<h1>`, `lang`, viewport, title, labelled inputs, one `<main>`, no external URL, no inline `<script>` body, no inline `on*` handler. `auth.js` contains no `innerHTML`, `eval`, `document.write`, `localStorage`, `sessionStorage` or `http`.
26. The pages and `auth.js` contain none of: `MONITOR_TOKEN`, `TWILIO_AUTH_TOKEN`, `OPENAI_API_KEY`, `sk-`.
27. The Twilio and Telegram webhook routes are unchanged: a request with a valid cookie but no signature or secret still gets 403 or 503.
28. `GET /auth/login`, `GET /auth/logout` and `GET /auth/google/connect` return 405. `POST /auth/google/status` returns 405.
29. Every route registered in `app.py` that starts with `/auth/` is listed in this plan (a test lists `app.routes` and compares with the table).
30. The updated `tests/test_landing.py` passes (see "Test updates"). The full suite passes: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q -p no:cacheprovider` (baseline: 677 passed before the onboarding and app-page tests were added; the count only goes up).

Manual checks (lead or tester, one pass, not automated): start the app; open `/signup` signed out and reach `/signin?next=/signup`; wrong token shows the error; right token returns to `/signup`; Connect opens Google consent on this machine; status shows connected; `secrets/token.json` has all four scopes; from a phone or a tunnel the Connect button is refused.

## Order of work

| Step | Agent | Task |
| --- | --- | --- |
| 0 | lead | Approve this plan and each copy row marked "NEEDS LEAD APPROVAL". |
| 1 | integrations-builder | `tools/google_auth.py` helpers (no dependency on app.py). Report the `timeout_seconds` check. |
| 2 | runtime-builder | Run in parallel with step 1 against the three function names above. Session helpers, `require_token` cookie path, redirect rule, auth routes, local guard, pages, `auth.js`, styles, Sign out button. Apply the approved copy rows. Run the existing tests. |
| 3 | tester | `tests/test_local_auth.py` and the `tests/test_landing.py` updates. Run the full suite. |
| 4 | reviewer | `docs/reviews/m6-local-auth.md`. Check: cookie forgery, open redirect, tunnel bypass of the local guard, secret leaks, webhook routes unchanged, copy truth. BLOCKING items go to the owner (max 2 rounds). |
| 5 | docs-writer | Tick `TODO.md` section 2. Add judge setup notes: create a Google Cloud OAuth client of type "Desktop app", save it as `secrets/credentials.json`, set `MONITOR_TOKEN`, `GOOGLE_CREDENTIALS_FILE`, `GOOGLE_TOKEN_FILE` in `.env`, run the app, sign in, press Connect Google, restart the agent. Note that the webhooks still need a tunnel. |
| 6 | lead | Update `docs/STATUS.md`. |

## Open questions for the lead
1. Approve the copy table (including removal of "Design sample data" on the two auth pages).
2. Add a login lockout (for example 5 wrong tries per minute gives 429)? Not in the approved design. Default: no.
3. Landing nav labels "Sign up" and the hero button still point to `/signup`. Rename them to "Connect Google"? Default: leave the labels and the links.
4. Reconnect while already connected is a no-op (state `connected`). Is this acceptable, or is a "Reconnect" action needed for a revoked token? Default: no-op.
