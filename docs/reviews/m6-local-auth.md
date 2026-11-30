# Review: m6-local-auth

Plan: `docs/plans/m6-local-auth.md`. Scope: `src/backoffice/app.py` (auth routes, `require_token`, `_is_local_request`, cookie code), `src/backoffice/tools/google_auth.py` (connect helpers, `timeout_seconds`), `src/backoffice/monitor/web/{signin.html,signup.html,auth.js,styles.css,index.html}`, `tests/test_local_auth.py`, `tests/test_landing.py`.

Test run: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q -p no:cacheprovider` -> **1211 passed**, 0 failed.

Result: **1 BLOCKING, 9 NIT.**

## Checked and fine

- **Cookie forgery / timing** (`app.py:48-69`): HMAC-SHA256 keyed by `MONITOR_TOKEN`, message `session:<ts>`, compared with `hmac.compare_digest`. `ts` must be ASCII digits; extra or missing parts are rejected; very long digit strings make `int()` raise, which is caught. Age window `-60 <= age <= 43200` uses wall-clock `time.time()`, not the demo Clock. No other `hmac.new` in the app uses `MONITOR_TOKEN` as a key, so there is no signing oracle. A token change invalidates all sessions (tested).
- **Open redirect** (`app.py:127-128`, `:251-255`): `next` is checked against the fixed list `("/monitor", "/signup")`. `/signin?next=` reflects only a value from that list, so no user text reaches HTML.
- **CSRF**: login, logout and connect all reject `Sec-Fetch-Site: cross-site` or an `Origin` whose netloc differs from `Host` (an `Origin: null` also fails). The cookie is `SameSite=Strict` and `HttpOnly`. Login CSRF is harmless because it needs the token.
- **Local guard** (`app.py:106-113`): checks a loopback `client.host`, a loopback `Host` hostname (which also blocks DNS rebinding) and that no `X-Forwarded-For`, `X-Forwarded-Host` or `Forwarded` header is present. `main()` binds uvicorn to `127.0.0.1`, so a LAN client cannot connect. Through ngrok, uvicorn's default `proxy_headers` (trusted from 127.0.0.1) rewrites `client.host` from XFF, and the header check also fires, so the request is blocked twice. Connect needs local + session + same-origin.
- **Secrets (rule 13)**: the login field is never echoed, logged or put in a URL. Status messages are fixed strings. `_run_connect` logs only `type(exc).__name__`. Tests use sentinels in the token file, the credentials path and the exception text, and check `caplog` and `capsys`.
- **Rule 15 / webhooks**: the Twilio and Telegram routes are not in the diff. A valid cookie with no signature still gets 403/503 (tested).
- **Rule 12 / pause**: `/pause` and `/resume` still go through `require_token` and never redirect. Login and logout are not outgoing actions.
- **Thread safety** (`google_auth.py:95-130`): the module lock covers check-and-set of `running` and the thread start. `get_credentials` runs outside the lock. The worker takes the lock only to set the final state, so there is no deadlock. One run at a time is tested with 8 parallel callers. `timeout_seconds` exists in the installed google-auth-oauthlib 1.5.0 (`flow.py:384`).
- **`:target` error line**: `signin.html:29` has `<p id="error" class="err" role="alert">`. `styles.css:519-520` has `.err{display:none}` and `.err:target{display:block}` (specificity 0,2,0). No other rule sets `display` on `p`, `.card p` or `#error`. The login failure `Location` is `/signin?error=1#error`, and browsers keep the fragment of a 303 Location. The line shows on failure and stays hidden otherwise. This was verified by reading the code; there is no automated test (see N6).
- **Tests**: they cover criteria 1-30, with real assertions for forged, expired, future and old-token cookies, `next` values, tunnel headers, IPv6 loopback, one thread per run, fixed messages and the 300 s timeout.

## BLOCKING

### B1. The sign-up copy says Sheets and Docs are optional, but the code reports an error unless all four are granted
- `src/backoffice/monitor/web/signup.html:66`: "Google lists each access on its own screen. Gmail and Calendar are required. Sheets and Docs add records and notes."
- `src/backoffice/tools/google_auth.py:61` (`_MSG_PARTIAL` "Allow all four ...") and `is_connected()` (`set(SCOPES) <= saved`) treat a missing Sheets or Docs scope as `error`.
- A judge who follows the page and unticks Docs gets "Not all access was allowed". The page claims something the product does not do, and the plan itself contradicts itself here.
- Fix (pick one; the lead approves the copy):
  - (a) Change `signup.html:66` to "Google lists each access on its own screen. Allow all four: Gmail, Calendar, Sheets and Docs." This is the preferred one-line fix, and the logic needs no change.
  - (b) Keep the copy. Make `is_connected()` check `BASE_SCOPES` for `connected`, and have `connect_status` add a fixed note when Sheets or Docs is missing.

## NIT

### N1. A wrong token drops `next`
`src/backoffice/app.py:140` always redirects to `/signin?error=1#error`. A user coming from `/signup` who mistypes once lands on `/monitor` after the retry. Fix: `RedirectResponse(f"/signin?error=1&next={_safe_next(form.get('next'))}#error" if form.get("next") in NEXT_ALLOWED else "/signin?error=1#error", 303)`. The value is still from the fixed list.

### N2. No brute-force limit on `/auth/login`
`src/backoffice/app.py:131`. The app is reachable through the ngrok tunnel used for the webhooks, so the form can be hammered from the internet. Basic auth on `/monitor` had the same exposure before, and the lead's default is no lockout (open question 2), so this is not blocking. Cheap fix: a module-level `deque` of failure timestamps, where more than 10 failures in 60 s gives a 429 until the window clears. Also tell judges in the setup notes to use a long random `MONITOR_TOKEN`.

### N3. Stateless session: a copied cookie still works after Sign out
`app.py:148-155` clears only the browser cookie. A copied cookie value is valid for up to 12 h. Accepted by the plan design. Document it in SAFETY.md ("rotate MONITOR_TOKEN to end all sessions").

### N4. Landing copy still promises account sign-up and a web setup
- `src/backoffice/monitor/web/index.html:56` and `:157`: "Sign up with Google". There is no account and no Google login; `/signup` is now "Connect Google".
- `index.html:152`: "answer six short steps ... before anything is saved". The six onboarding pages are design samples, and the real setup happens on the owner channel.
- These rows are lead decisions (open question 3 and the approved copy table). Suggest "Connect Google" for both buttons, and "then set up your rules on Telegram" for line 152.

### N5. Two consent flows can race on the token file
`google_auth.py:28-50`. `GmailTool`/`CalendarTool` call `get_credentials(BASE_SCOPES)` lazily (`tools/calendar.py:24`). With no token at startup, the poller can open its own consent with no timeout, in parallel with Connect. Whichever flow finishes last writes `token.json`. A 2-scope write after a 4-scope write makes the status fall back to "not connected". Fix: wrap the consent and write part of `get_credentials` in a module-level `threading.Lock` (a separate lock from `_lock`). Or document "press Connect Google before the first poll".

### N6. Test gaps (small)
- No test that `GET /signin?next=/signup` puts `value="/signup"` in the hidden input, or that `GET /signin?next="><script>` reflects nothing. Add both to `tests/test_local_auth.py`.
- No static test ties the redirect fragment to the page and CSS. Add: `'id="error"' in signin.html` and `".err:target" in styles.css`, next to criterion 4.
- `test_logout_clears_cookie_and_monitor_redirects` (`tests/test_local_auth.py:232-239`) calls `c.cookies.clear()` by hand, so it never shows that `Max-Age=0` evicts the cookie. Fix: drop the manual clear. After logout, send no explicit `Cookie` header and assert `"bo_session" not in c.cookies` and that `/monitor` with `Accept: text/html` gives 303.

### N7. `run_local_server` prints the consent URL (with `client_id`) to stdout
`google_auth.py:47`. This is library default behaviour and comes from the old CLI path. A client id is not a secret, but plan rule 7 keeps it out of responses, and stdout may end up in `traces/`. Fix: pass `authorization_prompt_message=""` in the connect path.

### N8. `/auth/google/status` redirects to sign-in, but the plan says 401
- `app.py:116-125`: `require_local_session` passes `"/signin?next=/signup"` for both routes.
- So a signed-out `GET /auth/google/status` with `Accept: text/html` gets a 303. The plan's redirect rule covers only `GET /monitor` and `POST /auth/google/connect`, and the route table says status returns 503/403/401.
- `test_status_html_unsigned_redirects_to_signin_next` locks this deviation in.
- It is harmless, because `auth.js` sends `Accept: application/json`.
- Fix: pass `redirect_to` only when `request.method == "POST"`, and change the test to expect 401. Or ask the architect to amend the plan.

### N9. "Do not trust X-Forwarded-Proto" is not true at runtime
- `app.py:143`, `:153`: `secure=request.url.scheme == "https"`.
- uvicorn's default `ProxyHeadersMiddleware` (trusted for 127.0.0.1 peers) sets the scheme from `X-Forwarded-Proto`. So behind the ngrok https tunnel the cookie gets `Secure`.
- The effect is benign: it only adds `Secure`. Do not let SAFETY.md or the plan claim the header is ignored.
- The same middleware also rewrites `client.host` from XFF. With `ngrok --host-header=rewrite` the Host check passes, so the `X-Forwarded-*` header check is the part that actually blocks the tunnel. Keep it.

## Not in scope, noted
- `src/backoffice/tools/google_auth.py:10`: `load_dotenv(dotenv_path='.env')` at import. This is not a hit for this task:
  - The line predates this diff. It loads `.env` into env vars, and the code then reads `os.getenv`.
  - The plan forbids new import-time work in this module.
  - Track it separately: move `load_dotenv` to the `app.main()` / CLI entry point (integrations-builder).
- The `index.html` WhatsApp -> Telegram copy changes in this working tree come from the Telegram/landing work, not from this plan. They match the Telegram channel (`channels/telegram.py:122` uses an inline keyboard), so the button copy is true.
