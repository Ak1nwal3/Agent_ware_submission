# Plan: m6-onboarding (desktop onboarding pages, static)

Approved parent plan: `/home/rbj/.claude/plans/do-you-understand-the-crispy-treasure-of-f76db49f-3295-4454-bc59-ec0d84dc1f91.md`. Follow it.

## Contract changes
None. This task changes no file in `src/backoffice/contracts/`.

## Goal
Serve seven clickable static onboarding pages from the FastAPI app. The pages use sample data only. The pages do not save, upload, post or fetch. The pages do not read the store. No existing route changes.

Out of scope: Step 1 (sign in), the auth pages, web sign-in, web upload endpoint, web transcription, the rule 14 exception for web setup. These stay in `TODO.md` section 3.

Spec sections: none change. AGENTS.md rules 3, 13, 14 and 15 stay true (see Rules).

## Design source
Design exports folder (read with Read; the builder has no Pen tools):
`/tmp/claude-1000/-home-rbj-Documents-Projects-Agent-ware-submission/f76db49f-3295-4454-bc59-ec0d84dc1f91/scratchpad/design-ref/`

| Slug | HTML export | PNG (node id) |
| --- | --- | --- |
| `welcome` | `onb-welcome.html` | `png/rTZwi.png` |
| `profile` | `onb-profile.html` | `png/hNLqM.png` |
| `services` | `onb-services.html` | `png/XJfjS.png` |
| `hours` | `onb-hours.html` | `png/w0Az9a.png` |
| `rules` | `onb-rules.html` | `png/OrT1m.png` |
| `telegram` intro | `onb-tg1.html` | `png/Te4dW.png` |
| `telegram` connect | `onb-tg2.html` | `png/gq6oI.png` |
| `telegram` waiting | `onb-tg3.html` | `png/OUdnK.png` |
| `telegram` confirm | `onb-tg4.html` | `png/q3CId.png` |
| `telegram` connected | `onb-tg5.html` | `png/hB8DZ.png` |
| `telegram` failed (5 variants) | `onb-tg6.html` | `png/LgdF5.png` |
| `review` | `onb-review.html` | `png/TmiIV.png` |
| input states (steps 2 to 5) | `onb-inputstates.html` | `png/PUm6B.png` |

Use the exports for copy, tokens and sizes only. Do not ship an export (absolute positions). Hand-write semantic, responsive HTML. If a file is missing, stop and report. Do not invent copy. Do not redesign.

## Slug whitelist (exact)
```
welcome, profile, services, hours, rules, telegram, review
```
Page order and Back and Continue chain: `welcome` > `profile` > `services` > `hours` > `rules` > `telegram` > `review`. `welcome` has no Back. `review` has no Continue; it has "Confirm and open the monitor" (link to `/monitor`).

## State names for `?state=`
Names are lowercase with hyphens. An unknown value falls back to the page default. No value is written to the page as HTML (use `classList` and `hidden` only).

| Page | Allowed `?state=` values |
| --- | --- |
| `profile`, `services`, `hours`, `rules` | `manual` (default), `voice-ready`, `voice-recording`, `voice-recorded`, `voice-reading`, `voice-failed`, `voice-filled`, `image-ready`, `image-selected`, `image-reading`, `image-failed`, `image-filled` |
| `telegram` | `intro` (default), `connect`, `waiting`, `confirm`, `connected`, `failed` |
| `telegram` with `failed`: `?state=failed&reason=` | `expired`, `used`, `unconfirmed`, `blocked`, `unreachable` (default `expired`) |
| `welcome`, `review` | none |

Failure variants map to the Pen headings: `expired` "Link expired", `used` "Link already used", `unconfirmed` "Account not confirmed", `blocked` "Bot blocked", `unreachable` "Cannot reach Telegram".

Default state also needs a no-JavaScript view: the page must show real content (manual mode, Telegram intro) when `onboarding.js` does not run.

## Route table (app.py)

| Method | Path | Auth | Response | Status |
| --- | --- | --- | --- | --- |
| GET | `/onboarding` | none | `web/onboarding/welcome.html`, `text/html` | new |
| GET | `/onboarding/{slug}` | none | `web/onboarding/<slug>.html`, only if slug is in the whitelist; else 404 | new |
| all others | | | unchanged | existing |

Implementation notes:
1. Use the existing `WEB_DIR` and `_page()` helper. Add a module-level `ONBOARDING_SLUGS` tuple with the seven slugs. Build the file name from the whitelist entry, never from the raw request value (look up the match in the tuple, then use the tuple value).
2. Add the two routes before the `/assets` mount. Do not add `Depends(require_token)`. Do not call `get_toolbox()` or `get_store()`.
3. `/assets/onboarding/onboarding.js` is served by the existing mount. Pages load `/assets/styles.css` and `/assets/onboarding/onboarding.js`.
4. Do not edit the body of any existing function.

## Files and owners

| File | Owner | Action |
| --- | --- | --- |
| `docs/plans/m6-onboarding.md` | architect | create (this file) |
| `src/backoffice/monitor/web/onboarding/{welcome,profile,services,hours,rules,telegram,review}.html` | runtime-builder | create |
| `src/backoffice/monitor/web/onboarding/onboarding.js` | runtime-builder | create (small; no library, no `fetch`, no `XMLHttpRequest`, no storage, no cookie, no `innerHTML`) |
| `src/backoffice/monitor/web/styles.css` | runtime-builder | extend with onboarding classes; reuse tokens, `.btn-*`, `.badge-*`; keep one `@media (max-width: 640px)` block |
| `src/backoffice/app.py` | runtime-builder | add the two routes and the slug tuple only |
| `tests/test_onboarding_pages.py` | tester | create |
| `docs/reviews/m6-onboarding.md` | reviewer | create |
| `TODO.md` | docs-writer | update section 3 after the pages exist (pages built; wiring open) |
| `docs/STATUS.md` | lead | update |

`guard_paths.py` already allows these paths. No guard change.

## Rules for the pages
1. Pages are static HTML. Content shows without JavaScript (default state). JavaScript only switches states and runs the simulated sequences.
2. No network from a page: no `fetch`, no `XMLHttpRequest`, no `WebSocket`, no `sendBeacon`, no `<form action>`, no `method="post"`. A `<form>` is allowed only without `action`, and the submit is stopped in JS. Prefer no `<form>`.
3. No `getUserMedia`, no `MediaRecorder`, no `<input type="file">` that reads a file. The voice and image modes are simulated. The "Upload an image" control is a button that selects a sample file name.
4. No `localStorage`, `sessionStorage`, `document.cookie`, `indexedDB`.
5. Every page shows "Design sample data" near the sample values. The Telegram page also shows a visible "Planned" tag.
6. Copy comes from the Pen frames. No "WhatsApp" or "Twilio" word. No invented feature. A Pen sentence that claims a missing capability goes in the report; do not change it.
7. No external resource. No CDN, web font, external script, style sheet, image or iframe. System font stack. Inline SVG icons with `aria-hidden="true"` when decorative.
8. "Open Telegram" and "Copy link" have `data-todo="connect-telegram"`. "Copy link" copies a sample text only (`navigator.clipboard` with a safe fallback; no error shown if blocked).
9. Secrets never appear: no bot token, no webhook secret, no owner id, no `.env` value. Sample link such as `https://t.me/...` is NOT allowed (no external URL). Show the sample link as plain text, not as `href` or `src`.
10. The query string is data (rule 3). JS reads `state` and `reason`, compares them with a fixed list, and uses only the matched list entry. JS never writes a query value into the DOM.
11. Product name stays the placeholder "Back-Office Agent", in as few places as possible.
12. Do not change `/monitor`, `/audit`, `/pause`, `/resume`, `/health`, the Twilio webhook or the Telegram webhook.

Documentation and code comments follow ASD-STE100. Marketing and UI copy stays as designed.

## Quality floor
1. Visible keyboard focus: reuse the `:focus-visible` rule in `styles.css`; no `outline: none` without a replacement. Tab order follows reading order.
2. Every input, select and textarea has a `<label>` (or `aria-label` for a time or toggle control with no visible text).
3. Every state change announces: one `aria-live="polite"` region per page for status text (recording timer text, reading, filled, failed, Telegram state). Failure states use `role="alert"`. The timer text is not announced every second (update the live region on state change only).
4. `prefers-reduced-motion: reduce` removes the recording pulse, the reading spinner and any transition; the state still changes.
5. Contrast AA: 4.5:1 for body text, 3:1 for large text and UI borders on inputs and focus. Do not use colour alone for state (each state has text or icon).
6. Works at 390 px with no horizontal scroll. One column below `max-width: 640px`. Touch targets at least 44 px high on mobile.
7. Semantic landmarks: one `<main>`, a `<header>`, a `<nav aria-label="Progress">` with an ordered list for the progress bar; the current step has `aria-current="step"`.
8. One `<h1>` per page, no skipped heading level.
9. Stepper segments are done, current or to do, with text for assistive technology (for example visually hidden "Step 3 of 7, current").
10. Hidden states use the `hidden` attribute (not only CSS), so a hidden state is not read.

## Builder instructions (runtime-builder)
1. Read `AGENTS.md` and this plan.
2. Read `/home/rbj/.claude/plugins/cache/claude-plugins-official/frontend-design/1.1.1/skills/frontend-design/SKILL.md` by path. Follow it for type, spacing and restraint. The Pen design stays fixed.
3. Read the exports and view each PNG (table above). Read `src/backoffice/monitor/web/styles.css` and reuse its tokens.
4. Extend `styles.css`. Write the seven pages and `onboarding.js`.
5. Add the routes to `app.py`.
6. Run `PYTHONPATH=src .venv/bin/python -m pytest -q tests`. The suite must stay green.
7. Start the app. Open each page at 1440 px and 390 px. Force each `?state=`. Compare with the PNGs. No console errors.
8. Report (short): files changed, pass or fail, blockers.

Done means: seven pages, script, style extension and two routes exist; the suite passes; no rule above is broken.

## Edge cases
- `MONITOR_TOKEN` unset: onboarding pages still return 200.
- Slug `..`, `%2e%2e`, `%2F`, `welcome.html`, `Welcome`, empty or a trailing slash: 404 (or the framework's redirect to a whitelisted path, never a file).
- POST on `/onboarding` or `/onboarding/{slug}`: 405.
- `?state=<script>`, `?state=unknown`, `?reason=x`: page renders the default state; no query text appears in the DOM.
- JavaScript off: default state shows; Back and Continue links work as plain links.
- Pause flag (rule 12): the pages are not outgoing actions. The flag does not affect them.
- "Confirm and open the monitor" goes to `/monitor`; the browser shows the token prompt. Expected.

## Acceptance criteria
The tester turns each item into a test in `tests/test_onboarding_pages.py`. Use `make_app_client` from `tests/fakes.py`. Mock everything. No network. Parse with `html.parser` or regex. Add no dependency.

1. `GET /onboarding` returns 200 with `text/html` and no token; the body is the `welcome` page.
2. Each of the seven whitelisted slugs returns 200 with `text/html` and no token.
3. With `MONITOR_TOKEN` unset, criteria 1 and 2 still return 200.
4. An unknown slug (`nope`), a traversal slug (`..%2Fapp`, `%2e%2e/app.py`, `../x`) and a name with extension (`welcome.html`) return 404 and never return source code.
5. `POST` to `/onboarding` and to each slug returns 405.
6. `GET /assets/onboarding/onboarding.js` returns 200 with a JavaScript content type. `GET /assets/onboarding/nope.js` returns 404.
7. Each page has the text "Design sample data". The `telegram` page also has the text "Planned".
8. Each page except `welcome` and `review` has a progress bar with 7 segments. The segment for its own step has `aria-current="step"`. Steps before it are marked done.
9. Back and Continue links match the chain: each page links to its neighbours in the slug order. `welcome` has no Back. `review` has no Continue.
10. `review` has a link "Confirm and open the monitor" with `href="/monitor"`.
11. `review` lists the sample answers and a Connections list that names Telegram.
12. The `telegram` page contains the six state containers (`intro`, `connect`, `waiting`, `confirm`, `connected`, `failed`) and the five failure variants (`expired`, `used`, `unconfirmed`, `blocked`, `unreachable`), each with its Pen heading text.
13. Each of `profile`, `services`, `hours`, `rules` contains the three mode buttons (manual, voice note, image) and all input-state names from the table above (`voice-ready` to `image-filled`).
14. Each of those four pages contains the tag text "Filled from a voice note" and a failed state with `role="alert"`.
15. No page contains "WhatsApp", "Twilio" (case-insensitive) or "whatsapp:".
16. No page or `onboarding.js` contains `fetch(`, `XMLHttpRequest`, `WebSocket`, `sendBeacon`, `getUserMedia`, `MediaRecorder`, `localStorage`, `sessionStorage`, `document.cookie`, `indexedDB`, `innerHTML` or `eval(`.
17. No page has a `<form>` with `action`. No page has `type="file"` or `method="post"`. No `Set-Cookie` header in any page response.
18. No `src`, `href`, `@import` or `url(` points to `http://`, `https://` or `//` in any page, in `onboarding.js` strings used as URLs, or in `styles.css`. No `<iframe>`. The only `<link rel="stylesheet">` is `/assets/styles.css`. The only external-looking script is `/assets/onboarding/onboarding.js`.
19. Every internal `href` starting with `/` resolves: 200, or 401 for `/monitor`. None returns 404 or 500. Each `#fragment` matches an `id` on the same page.
20. "Open Telegram" and "Copy link" each have `data-todo="connect-telegram"`.
21. No page contains `MONITOR_TOKEN`, `TWILIO_AUTH_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `OPENAI_API_KEY`, the pattern `sk-`, or a bot-token pattern (`\d{6,}:[A-Za-z0-9_-]{30,}`).
22. Each page has `<html lang="en">`, the viewport meta tag, a non-empty `<title>`, one `<main>`, exactly one `<h1>`, and no skipped heading level.
23. Each `<input>`, `<select>` and `<textarea>` has a `<label for>` match, a wrapping label or an `aria-label`. Each `<img>` has `alt`. Each inline `<svg>` is `aria-hidden="true"` or named. Each icon-only button or link has an `aria-label`.
24. Each of `profile`, `services`, `hours`, `rules`, `telegram` has one element with `aria-live="polite"`. The hidden attribute is set on every non-default state container in the served HTML.
25. `styles.css` has `:focus-visible` with outline or box-shadow, no bare `outline: none`, one `@media (max-width: 640px)` block, `prefers-reduced-motion`, and WCAG AA ratios for `--text` on `--bg`, `--text` on `--surface`, `--muted` on `--bg` (computed).
26. Existing routes unchanged: `/`, `/signin`, `/signup` return 200; `/monitor`, `/audit`, `/pause`, `/resume` return 401 without token and 200 with it; `/health` returns `{"ok": true}`; Twilio webhook without signature returns 403 or 503; Telegram webhook without secret returns 403.
27. The `onboarding` route functions do not call `get_toolbox` or `get_store` (source check on `app.py`; the store audit count is unchanged after a page GET).
28. The full suite passes (736 tests before this task, plus the new file).

Total: 28 criteria. Criteria 8, 12 to 14, 22 to 25 are static checks.

## Order of work

| Step | Agent | Task |
| --- | --- | --- |
| 0 | lead | Approve this plan. Keep the `design-ref` folder in place until the build ends. |
| 1 | runtime-builder | Build styles, seven pages, script, routes. Report. |
| 2 | tester | Write `tests/test_onboarding_pages.py`. Run the full suite. |
| 3 | reviewer | Write `docs/reviews/m6-onboarding.md`. Check: rules 3, 13, 14, 15 below; slug whitelist; no network code; copy that claims missing capability; fidelity to the PNGs; quality floor. |
| 4 | lead | Send BLOCKING findings to runtime-builder (max 2 rounds). |
| 5 | docs-writer | Update `TODO.md` section 3. |
| 6 | lead | Update `docs/STATUS.md`. Commit in small commits (`onboarding: <what>`). |

## Rules check (for reviewer)
- Rule 3: query string and any page text are data. JS compares `state` and `reason` with fixed lists and never writes them to the DOM.
- Rule 13: no secret, token or `.env` value in any page, script or sample. Sample Telegram link is plain text, not a real link or token.
- Rule 14: pages change no config. A voice or image mode only fills sample values on the page. Nothing is saved, posted or applied. The real owner-confirmed draft flow stays in the chat channel.
- Rule 15: no webhook route changes. The two new routes are GET only and are not webhooks.
- Rule 12: pages are not outgoing actions.

## Out of scope (stays in TODO.md section 3)
- Web sign-in and sessions.
- Web upload endpoint and web transcription path.
- The rule 14 exception for web setup.
- Real Telegram connect flow (today: env values plus the `whoami` and `set-webhook` commands).
- Mobile Pen frames for onboarding.
