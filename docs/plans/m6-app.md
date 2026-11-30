# Plan: m6-app (desktop app pages, Telegram page and settings pages, static)

Approved parent plan: `/home/rbj/.claude/plans/do-you-understand-the-crispy-treasure-of-f76db49f-3295-4454-bc59-ec0d84dc1f91.md`. Follow it. The pattern is `docs/plans/m6-onboarding.md` (built, reviewed).

## Contract changes
None. This task changes no file in `src/backoffice/contracts/`.

## Goal
Serve 12 clickable static pages under `/app/...` from the FastAPI app: Dashboard, Activity, Approvals, Integrations, Telegram manage and seven Settings pages. The pages use sample data only. A page does not save, post, fetch or read the store. No existing route changes.

Out of scope (stay in `TODO.md`): real data, the real Pause, real approvals, saving settings, rule 14 flow for autonomy edits, Telegram test message and reconnect, mobile Pen frames, web sign-in. The Telegram connect screens already exist in `/onboarding/telegram`.

Spec sections: none change. AGENTS.md rules 3, 12, 13, 14 and 15 stay true (see Rules check).

## Design source
Design exports folder (read with Read; the builder has no Pen tools):
`/tmp/claude-1000/-home-rbj-Documents-Projects-Agent-ware-submission/f76db49f-3295-4454-bc59-ec0d84dc1f91/scratchpad/design-ref/`

| Slug | HTML export | PNG (node id) |
| --- | --- | --- |
| `dashboard` | `app-dashboard.html` | `png/OM7wh.png` |
| `activity` | `app-activity.html` | `png/wzRa9.png` |
| `approvals` (Pending tab) | `app-approvals.html` | `png/oanE8.png` |
| `approvals` (History tab) | `app-history.html` | `png/gOWkf.png` |
| `integrations` | `app-integrations.html` | `png/hH6aK.png` |
| `telegram` | `app-telegram.html` | `png/F0hal1.png` |
| `settings/business` | `app-s_business.html` | `png/JU2pZ.png` |
| `settings/services` | `app-s_services.html` | `png/B1yQU.png` |
| `settings/hours` | `app-s_hours.html` | `png/kTa14.png` |
| `settings/automation` | `app-s_automation.html` | `png/H7Svkp.png` |
| `settings/autonomy` | `app-s_autonomy.html` | `png/iSCUB.png` |
| `settings/notifications` | `app-s_notifications.html` | `png/DJSkG.png` |
| `settings/telegram` | `app-s_telegram.html` | `png/uC4BP.png` |
| shared components | `app-components.html` | `png/GXMUK.png` |
| page states | `app-states.html` | `png/razE7.png` |

Use the exports for copy, tokens and sizes only. Do not ship an export (absolute positions). Hand-write semantic, responsive HTML. If a file is missing, stop and report. Do not redesign.

## Pen copy that the pages must NOT use
The Pen has sentences that claim live data or a save. The pages are static, so these sentences would be false. Do not ship them. The lead decides later if the Pen needs a change.

| Pen text | Where | Rule for the page |
| --- | --- | --- |
| "Live, updated 2s ago" | top bar | Do not show. Show the "Design sample data" tag in its place. |
| "Settings saved. The agent uses them now." | States, Success | Do not build. No `?state=success`. |
| "Test message sent. Check Telegram." | States, Success | Do not build. |
| "Could not save. Your changes are still here." | States, Error | Do not build. The `error` state uses the Google Sheets banner only. |

## Extra strings approved by this plan
The Pen has no text for these. Use exactly these strings and no others that are new:

| Use | String |
| --- | --- |
| Inert button (`data-todo`) and approval toast | `Sample only: this button does nothing yet.` |
| Settings and autonomy Confirm result | `Sample only: nothing is saved.` |
| Approve, Edit reply, Reject toast | `Sample only: nothing is sent or saved.` |
| Review panel with no edits | `No changes to review.` |
| Activity search with no match | `No matching activity.` |
| Skip link | `Skip to content` |

## URL whitelists (exact)
```
APP_SLUGS         = ("dashboard", "activity", "approvals", "integrations", "telegram")
APP_SETTINGS      = ("business", "services", "hours", "automation", "autonomy", "notifications", "telegram")
```

| Method | Path | Auth | Response | Status |
| --- | --- | --- | --- | --- |
| GET | `/app` | none | `web/app/dashboard.html`, `text/html` | new |
| GET | `/app/{slug}` | none | `web/app/<slug>.html`, only if slug is in `APP_SLUGS`; else 404 | new |
| GET | `/app/settings/{section}` | none | `web/app/settings-<section>.html`, only if section is in `APP_SETTINGS`; else 404 | new |
| all others | | | unchanged | existing |

Notes:
1. `/app/dashboard` and `/app` return the same file. `/app/settings` (no section) returns 404. The sidebar Settings link goes to `/app/settings/business`.
2. Page history is a tab inside `approvals`. It has no URL.
3. Build the file name from the tuple value, never from the request value (look up the match in the tuple, then use the tuple value). Same pattern as `onboarding_page`.
4. Name the three route functions `app_index`, `app_page`, `app_settings_page`. Never name a function `app` (it hides the FastAPI object).
5. Add the routes before the `/assets` mount. No `Depends(require_token)`. No `get_toolbox()` and no `get_store()`. GET only. Do not edit the body of any existing function.
6. Pages load `/assets/styles.css`, `/assets/app/app.css` and `/assets/app/app.js`. The existing mount serves them. Do not edit `styles.css` (the onboarding tests count its media blocks).

## `?state=` names
Lowercase. An unknown value falls back to the page default. A value is never written to the page (use `hidden` and `classList` only). JS compares the value with a fixed array of exactly these six names.

| Name | Pen frame | Shows | Valid on |
| --- | --- | --- | --- |
| `loading` | Loading | Skeleton bars and the text "Loading your agent status..."; the page content is hidden; `aria-busy="true"` on `main` | all 12 pages |
| `empty` | Empty: approvals, Empty: new account | Approvals: "Nothing is waiting for you". Activity and Dashboard: "No activity yet" with an inert "Open Gmail" button (`data-todo="open-gmail"`) | `approvals`, `activity`, `dashboard`; other pages use the default |
| `error` | Error, second banner | Banner "Google Sheets needs access again. Quotes wait until you reconnect." with an inert "Reconnect" button (`data-todo="reconnect-sheets"`), above the page content (`role="alert"`) | all 12 pages |
| `paused` | Paused | The Paused banner, the Resume button, the "Paused" pill (same as a click on Pause) | all 12 pages |
| `disconnected` | Disconnected: Telegram, Disconnected: Google service | Banner "Telegram is not connected" with a link "Connect Telegram" to `/onboarding/telegram`; sidebar Telegram block shows "Not connected". On `dashboard` and `integrations` the banner "Gmail lost access" also shows, with an inert "Reconnect Gmail" (`data-todo="reconnect-gmail"`) | all 12 pages |
| `lost` | Connection lost | Grey banner "This page lost its connection. Showing the last data. Retrying..." (`role="status"`) | all 12 pages |

Only one state at a time. The default state is the normal page. The no-JavaScript view shows the default page: every state container has the `hidden` attribute in the served HTML.

## Behaviour (all in the page; no network, no storage)
Sample values come from the Pen frames. The page does not remember anything after a reload or a link click.

### Shell (all 12 pages)
1. Skip link, then `<aside>` with `<nav aria-label="Main">`: Dashboard, Activity, Approvals (count 2), Integrations, Settings. Below it the Telegram status block (link to `/app/telegram`, sample "Connected"). One link has `aria-current="page"`: Settings on all seven settings pages, the Telegram block on `/app/telegram`, else the page link.
2. `<header>` top bar: page title text (not an `<h1>`), the "Design sample data" tag, the "Running" pill, the Pause button, the sample time zone text from the Pen. No "Live, updated".
3. The page `<h1>` is the heading in the content area (for example "Autonomy").
4. Pause button: `type="button"`. Click toggles Pause and Resume in the page: top-bar pill, the Paused banner, the live region. Text: it stops customer emails; alerts to the owner still arrive. It never calls `/pause` or `/resume`. The strings `/pause` and `/resume` do not appear in any page or in `app.js`. A reload goes back to "Running". The page does not claim the real agent is paused.
5. Inert buttons carry `data-todo="<name>"`. A click announces "Sample only: this button does nothing yet." in the live region and changes nothing else.
6. Toast (Approvals only) is a text node set with `textContent`, shown in the live region, never HTML.

### Dashboard
Copy and layout from `OM7wh`: status cards, recent activity list, waiting approvals preview. Links go to `/app/activity` and `/app/approvals`.

### Activity
Filter chips (buttons with `aria-pressed`) filter the sample rows. The search box (a labelled `type="search"`) filters rows by text. A row opens with a disclosure button (`aria-expanded`, `aria-controls`) and shows input, decision, tool call, result and flags. With no match, show "No matching activity." The search text is only compared with row text. It is never written to the page.

### Approvals
Tabs Pending and History (ARIA tabs: `role=tablist`, roving `tabindex`, Left, Right, Home, End keys; History panel has `hidden`). Select a request in the list (buttons, `aria-current`). Approve, Edit reply and Reject mark it decided in the page: it leaves Pending, gets a row in History with a status badge (Approved, Edited, Rejected), the toast shows, the count in the sidebar and tab updates, focus moves to the next pending request, or to the "Nothing is waiting for you" heading when none are left.

### Integrations
Rows with status badges as in `hH6aK`. The Google Sheets row shows the "Needs attention" sample. "Reconnect" buttons are inert (`data-todo="reconnect-gmail|reconnect-calendar|reconnect-sheets"`). "Check all connections" is inert (`data-todo="check-connections"`).

### Telegram manage (`/app/telegram`)
Status, owner account, jobs list from `F0hal1`. The "Planned" tag shows by each feature the real backend lacks. "Send a test message" (`data-todo="send-test-message"`) and "Use a different account" (`data-todo="change-telegram-account"`) are inert. "Disconnect" (`aria-expanded`, `aria-controls`) opens an in-page confirm panel (not a modal; no focus trap). Focus moves to the panel heading. Escape and Cancel close it and return focus to Disconnect. Confirm shows the `disconnected` banner in the page with the text "Sample only: nothing is saved." Nothing is disconnected.

### Settings (seven pages)
Sub-nav (`<nav aria-label="Settings">`) with seven links. Fields are editable in the page and labelled. No `<form>`. "Review changes" opens an inline panel (not a modal) that lists each edited field as "before to after" (text nodes). With no edit, it shows "No changes to review." "Confirm" shows "Sample only: nothing is saved." and closes the panel. "Cancel" restores the sample values kept in a JS variable (not storage) and closes the panel. No text says or implies that a change is saved or in use.

| Page | Page-specific behaviour |
| --- | --- |
| `business` | Text fields from `JU2pZ`. |
| `services` | Rows with Edit and Delete (each button has an `aria-label` that names the row). "Add" appends a sample row cloned from a `<template>`. Delete removes the row in the page. Prices are the Pen sample values. |
| `hours` | One switch per day (`input type="checkbox" role="switch"`); the times hide when closed (as in onboarding). Appointment length and buffer fields from `kTa14`. |
| `automation` | Fields and switches from `H7Svkp`. Follow-ups show a max of 2 as in the Pen. |
| `autonomy` | Three columns (Acts alone, Asks me first, Never). Only the five marked items (Bookings, Reschedule and cancel, Reminders, Follow-ups, Labels) have a move button (`aria-label`: "Move <item> to Asks me first" or "Move <item> to Acts alone"). A moved item may move back. No item moves into "Never". No item enters "Acts alone" unless it started there. Locked items show a lock icon with a text name for assistive technology and have no move button. After a move, focus stays on the moved item's button and the live region says where the item is now. No drag and drop. The Pen banner "Rule changes need your confirmation on Telegram. Email text can never change these rules." stays visible. |
| `notifications` | Switches and the daily summary time (a labelled `<input type="time">`). |
| `telegram` | Owner authorization from `uC4BP`. The "Planned" tag shows. Inert buttons use the `data-todo` names above. |

## Files and owners

| File | Owner | Action |
| --- | --- | --- |
| `docs/plans/m6-app.md` | architect | create (this file) |
| `src/backoffice/monitor/web/app/{dashboard,activity,approvals,integrations,telegram}.html` | runtime-builder | create |
| `src/backoffice/monitor/web/app/settings-{business,services,hours,automation,autonomy,notifications,telegram}.html` | runtime-builder | create |
| `src/backoffice/monitor/web/app/app.js` | runtime-builder | create in run A, extend in run B |
| `src/backoffice/monitor/web/app/app.css` | runtime-builder | create in run A, extend in run B (reuse tokens, `.btn-*`, `.badge-*`, `.tag` from `styles.css`; one `@media (max-width: 640px)` block) |
| `src/backoffice/app.py` | runtime-builder | add the tuples and three routes only |
| `tests/test_app_pages.py` | tester | create |
| `docs/reviews/m6-app.md` | reviewer | create |
| `TODO.md` | docs-writer | update (app pages built; real data, real Pause, real approvals, settings save, rule 14, Telegram test message and reconnect open) |
| `docs/STATUS.md` | lead | update |

`guard_paths.py` already allows these paths. No guard change.

## Runs for runtime-builder
Run A, then tester, then run B. Never in parallel (both edit `app.js`, `app.css` and `app.py`).

**Run A (shell and first three pages)**
1. `app.css`: shell, sidebar, top bar, Toggle, Chip, Badge, Banner, Toast, skeleton, tabs, list and table styles, the 640 px block, reduced motion.
2. `app.js`: state switch (`?state=`), pause toggle, live region, inert `data-todo`, toast, skip link target. Write it so run B can add page modules without a rewrite.
3. Pages: `dashboard`, `activity`, `approvals` (Pending and History).
4. `app.py`: `APP_SLUGS = ("dashboard", "activity", "approvals")`, `APP_SETTINGS = ()`, and the three routes. Run B adds the other names. At the end of run B the tuples equal the whitelists above.
5. Tester writes `tests/test_app_pages.py` for these pages.

**Run B (the rest)**
1. Pages: `integrations`, `telegram`, the seven `settings-*` pages.
2. `app.js`: Telegram confirm panel, settings review panel, services rows, hours switches, autonomy moves.
3. `app.css`: extend. `app.py`: complete both tuples.
4. Tester extends the test file. Reviewer reviews the whole task.

Builder instructions (both runs):
1. Read `AGENTS.md` and this plan.
2. Read `/home/rbj/.claude/plugins/cache/claude-plugins-official/frontend-design/1.1.1/skills/frontend-design/SKILL.md` by path. Follow it for type, spacing and restraint. The Pen design stays fixed.
3. Read the exports and view each PNG in the table. Read `styles.css`, `onboarding.js` and the onboarding pages. Reuse their tokens and patterns.
4. Run `PYTHONPATH=src .venv/bin/python -m pytest -q tests`. The suite must stay green.
5. Start the app. Open each page at 1440 px and 390 px. Force each `?state=`. Compare with the PNGs. No console errors.
6. Report (short): files changed, pass or fail, blockers, and any Pen sentence that claims a missing capability.

Done means for run B: 12 pages, `app.js`, `app.css` and three routes exist; the suite passes; no rule in this plan is broken.

## Rules for the pages
1. Pages are static HTML. The default content shows without JavaScript. JavaScript only switches states and runs sample behaviour.
2. No network from a page: no `fetch`, `XMLHttpRequest`, `WebSocket`, `EventSource`, `sendBeacon`, `<form>`, `action`, `method="post"`.
3. No storage: no `localStorage`, `sessionStorage`, `document.cookie`, `indexedDB`. No `getUserMedia`, `MediaRecorder`, `type="file"`.
4. No HTML from strings: no `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `DOMParser`, `createContextualFragment`, `eval(`, `new Function`. Build new nodes with `cloneNode` of a `<template>` and `textContent`.
5. No inline `<script>`, no `on*=` attribute, no `javascript:` link. No `mailto:` or `tel:` link.
6. No external resource: no CDN, web font, external script, style sheet, image or iframe. System font stack. Inline SVG icons with `aria-hidden="true"` when decorative.
7. Every internal `href` points to `/app...`, `/onboarding/telegram` or `/assets/...`. No link to `/monitor`, `/audit`, `/pause`, `/resume`.
8. No "WhatsApp" or "Twilio" word. Copy comes from the Pen and the extra-strings table. No invented feature.
9. No secret, token, owner id or `.env` value. Sample values only. No sample link as `href` or `src`.
10. The product name stays the placeholder "Back-Office Agent".
11. The query string is data (rule 3). JS compares `state` with a fixed array and uses only the matched array entry.
12. Do not change `/monitor`, `/audit`, `/pause`, `/resume`, `/health`, the Twilio webhook or the Telegram webhook.

Documentation and code comments follow ASD-STE100. UI copy stays as designed.

## Quality floor
1. Visible keyboard focus on every control: reuse `:focus-visible`; no bare `outline: none`. Tab order follows reading order. A skip link is the first focusable item.
2. Every input, select and textarea has a `<label for>` or `aria-label`. Every switch has a visible or `aria-label` name. Every icon-only button has an `aria-label`.
3. One `aria-live="polite"` region per page for status text (pause, toast, inert click, autonomy move, filter result count). Failure banners use `role="alert"`. Info banners use `role="status"`.
4. `prefers-reduced-motion: reduce` removes the skeleton pulse, toast animation and all transitions. The state still changes.
5. Contrast AA: 4.5:1 for body text and badge text on its own background, 3:1 for large text, UI borders and icons. Do not use colour alone (each status has text or an icon with a name).
6. At 390 px: no sideways scroll on all 12 pages and all states. One column below `max-width: 640px`. The sidebar becomes a wrapped link row at the top. Tables become stacked lists. Touch targets are at least 44 px high.
7. Landmarks: one `<main id="main">`, one `<header>`, `<nav aria-label="Main">`, and `<nav aria-label="Settings">` on settings pages. One `<h1>` per page. No skipped heading level.
8. Hidden states and closed panels use the `hidden` attribute (not only CSS), so assistive technology does not read them.
9. Focus management: after approve or reject, after a panel opens or closes, and after a state change by click, focus goes to a named target (see Behaviour). Focus is never lost to `body`.

## Edge cases
- `MONITOR_TOKEN` unset: app pages still return 200.
- Slug `..`, `%2e%2e`, `%2F`, `dashboard.html`, `Dashboard`, empty, trailing slash: 404 (or a framework redirect to a whitelisted path), never a file.
- `/app/settings/dashboard` and `/app/telegram/x`: 404.
- POST, PUT, PATCH or DELETE on any app path: 405.
- `?state=<script>`, `?state=success`, `?state=unknown`: the default page; no query text in the DOM.
- JavaScript off: the default page shows; links work; the Approvals History tab and the settings review panel need JavaScript (accepted).
- Rule 12: the pages are not outgoing actions. The pause flag does not affect them. The in-page Pause does not set the flag.

## Acceptance criteria
The tester turns each item into a test in `tests/test_app_pages.py`. Use `make_app_client` from `tests/fakes.py`. Mock everything. No network. Parse with `html.parser` or regex. Add no dependency. After run A, test only the pages that exist. After run B, test all.

Routes
1. `GET /app` returns 200, `text/html`, no token. The body is the Dashboard page (same `<title>` and `<h1>` as `/app/dashboard`).
2. Each of the five `APP_SLUGS` returns 200, `text/html`, no token.
3. Each of the seven `APP_SETTINGS` at `/app/settings/{section}` returns 200, `text/html`, no token.
4. With `MONITOR_TOKEN` unset, criteria 1 to 3 still return 200.
5. These return 404 and never return source code: `/app/nope`, `/app/settings`, `/app/settings/nope`, `/app/settings/dashboard`, `/app/dashboard.html`, `/app/Dashboard`, `/app/..%2Fapp.py`, `/app/%2e%2e/app.py`, `/app/settings/..%2F..%2Fapp.py`, `/app/telegram/x`.
6. POST, PUT and DELETE on `/app`, on each slug and on each settings section return 405.
7. `GET /assets/app/app.js` returns 200 with a JavaScript content type. `GET /assets/app/app.css` returns 200 with a CSS content type. `GET /assets/app/nope.js` returns 404.
8. Existing routes unchanged: `/`, `/signin`, `/signup` and `/onboarding` return 200; `/monitor`, `/audit`, `/pause` and `/resume` return 401 without token and 200 with it; `/health` returns `{"ok": true}`; the Twilio webhook without signature returns 403 or 503; the Telegram webhook without secret returns 403.
9. The three app route functions do not call `get_toolbox` or `get_store` (source check on `app.py`). The audit count and the pause flag are unchanged after a GET of every page.

Shell
10. Each page has the text "Design sample data". `/app/telegram` and `/app/settings/telegram` also have "Planned". No page has "Live, updated".
11. Each page has a `<nav aria-label="Main">` with links to `/app/dashboard`, `/app/activity`, `/app/approvals`, `/app/integrations` and `/app/settings/business`, a Telegram block link to `/app/telegram`, and exactly one `aria-current="page"` in the sidebar (Settings on settings pages, the Telegram block on `/app/telegram`).
12. Each settings page has `<nav aria-label="Settings">` with seven links to the seven section URLs, and one `aria-current="page"` that matches the page.
13. Each page has a Pause button (`type="button"`), a "Running" pill and a Paused banner with the `hidden` attribute. The banner text says customer emails stop and owner alerts still arrive.
14. The strings `/pause` and `/resume` do not appear in any app page or in `app.js`. No page links to `/monitor` or `/audit`.
15. The sidebar Approvals count is the same number on every page and equals the number of pending requests on the Approvals page.

States
16. Each page has a hidden container or banner for each state in its "Valid on" column (`loading`, `error`, `paused`, `disconnected`, `lost` on all 12; `empty` on `dashboard`, `activity`, `approvals`). Each carries the Pen heading or text named in the state table. No state container is visible in the served HTML.
17. `app.js` has one array with exactly the six state names, reads `URLSearchParams`, and does not pass a query value to `textContent`, `setAttribute` or any DOM write.
18. No page has a `success` state container. No page or script contains "Settings saved", "agent uses them now", "Test message sent" or "Could not save". Every use of the word "saved" is inside "nothing is saved".

Page content
19. `activity` has filter chips with `aria-pressed`, a labelled search input, and rows with disclosure buttons that have `aria-expanded` and `aria-controls`.
20. `approvals` has `role="tablist"` with two `role="tab"` (Pending, History) and two `role="tabpanel"` (History has `hidden`). Each pending request has buttons with the texts "Approve", "Edit reply" and "Reject". The empty-state container has the text "Nothing is waiting for you".
21. `integrations` has a row for each integration in `hH6aK`, a "Needs attention" badge on the Google Sheets row, and `data-todo` on every "Reconnect" button and on "Check all connections".
22. `/app/telegram` has `data-todo="send-test-message"` and `data-todo="change-telegram-account"`. The Disconnect button has `aria-expanded="false"` and `aria-controls`. The confirm panel has `hidden`, a Confirm button and a Cancel button.
23. Each settings page has "Review changes" and "Cancel" buttons (`type="button"`) and a review panel with `hidden`. `app.js` contains the string "Sample only: nothing is saved."
24. `settings-services` has an add button, a `<template>` for a new row, and Edit and Delete buttons whose `aria-label` names the row.
25. `settings-hours` has seven day rows. Each has one `role="switch"` checkbox with a label.
26. `settings-autonomy` has the columns "Acts alone", "Asks me first" and "Never". Exactly five items have a move button. The "Never" column has no button. The rule 14 banner text is present.
27. `settings-notifications` has labelled switches and a labelled `type="time"` input.

Safety and code
28. No app page or `app.js` contains: `fetch(`, `XMLHttpRequest`, `WebSocket`, `EventSource`, `sendBeacon`, `getUserMedia`, `MediaRecorder`, `localStorage`, `sessionStorage`, `document.cookie`, `indexedDB`, `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `DOMParser`, `createContextualFragment`, `eval(`, `new Function`.
29. No app page has `<form`, `action=`, `method="post"`, `type="file"`, inline `<script>` content, an `on*=` attribute, `javascript:`, `mailto:` or `tel:`. No response has a `Set-Cookie` header.
30. No `src`, `href`, `@import` or `url(` points to `http://`, `https://` or `//` in any page, `app.js` or `app.css`. No `<iframe>`. The only stylesheets are `/assets/styles.css` and `/assets/app/app.css`. The only script is `/assets/app/app.js`.
31. Every internal `href` starting with `/` is in `/app...`, `/onboarding/telegram` or `/assets/...`, and resolves with 200. Each `#fragment` and each `aria-controls` value matches an `id` on the same page.
32. No page contains "WhatsApp", "Twilio" (case-insensitive) or "whatsapp:". No page or script contains `MONITOR_TOKEN`, `TWILIO_AUTH_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `OPENAI_API_KEY`, `sk-`, or the pattern `\d{6,}:[A-Za-z0-9_-]{30,}`.

Accessibility (static)
33. Each page has `<html lang="en">`, the viewport meta tag, a non-empty `<title>`, one `<main id="main">`, one `<header>`, exactly one `<h1>`, no skipped heading level, and a skip link as the first focusable element (its target is `#main`).
34. Each `<input>`, `<select>` and `<textarea>` has a `<label for>`, a wrapping label or an `aria-label`. Each `<img>` has `alt`. Each inline `<svg>` is `aria-hidden="true"` or named. Each icon-only button or link has an `aria-label`.
35. Each page has exactly one `aria-live="polite"` region. Each error or failure banner has `role="alert"`; each `lost` banner has `role="status"`.
36. `app.css` has `:focus-visible` with an outline or box-shadow, no bare `outline: none`, exactly one `@media (max-width: 640px)` block, and a `prefers-reduced-motion: reduce` block that stops animation and transition. The tester computes WCAG AA ratios (at least 4.5) for `--text` on `--bg` and `--surface`, `--muted` on `--bg`, `--surface` and `#F5F2EC`, and each `--acted`, `--asked`, `--paused`, `--failed`, `--neutral` on its `-bg` colour (values from `styles.css` and `app.css`).

Suite
37. The full suite passes (930 tests before this task, plus the new file).

Total: 37 criteria. Criteria 10 to 18 and 28 to 36 are static checks. Behaviour (keyboard, focus, 390 px, tabs, moves, pause toggle) is checked by the reviewer in a browser; see below.

## Reviewer checks (manual, in a browser)
1. Open all 12 URLs at 1440 px and 390 px. `document.documentElement.scrollWidth` is not larger than `window.innerWidth`. Repeat for each `?state=`.
2. Use only the keyboard: skip link, tabs (arrow keys), disclosure rows, Approve and Reject, autonomy moves, Disconnect panel (Escape), Review changes panel. Focus is always visible and never lost.
3. Turn on reduced motion. No pulse and no transition.
4. Click Pause. In the network panel, no request goes out. `/monitor` still shows the real pause flag unchanged.
5. Confirm on every settings page says "Sample only: nothing is saved." and no text says a change is saved.
6. Compare each page with its PNG. List any Pen sentence that claims a missing capability.
7. Zero BLOCKING findings before the lead marks the task done. Maximum 2 rounds.

## Order of work

| Step | Agent | Task |
| --- | --- | --- |
| 0 | lead | Approve this plan. Keep `design-ref` in place until the build ends. |
| 1 | runtime-builder | Run A. |
| 2 | tester | Write `tests/test_app_pages.py` for run A pages. Run the full suite. |
| 3 | runtime-builder | Run B. |
| 4 | tester | Extend the tests. Run the full suite. |
| 5 | reviewer | Write `docs/reviews/m6-app.md`. |
| 6 | lead | Send BLOCKING findings to runtime-builder (max 2 rounds). |
| 7 | docs-writer | Update `TODO.md`. |
| 8 | lead | Update `docs/STATUS.md`. Commit in small commits (`app: <what>`) only when the owner says so. The Pen file is a separate commit. |

## Rules check (for reviewer)
- Rule 3: the query string, the search text and all page text are data. JS compares values with fixed lists and never writes them to the page as HTML.
- Rule 12: the pages are not outgoing actions. The in-page Pause does not call `/pause`, does not set the flag and does not claim the agent is paused.
- Rule 13: no secret, token, owner id or `.env` value in any page, script or sample.
- Rule 14: the pages change no config. The Settings and Autonomy pages only simulate edits, never claim a save, and show that rule changes need confirmation on Telegram. Autonomy moves only go between "Acts alone" and "Asks me first" for the five marked items, so the page cannot make the agent act with less approval than the rules allow.
- Rule 15: no webhook route changes. The three new routes are GET only and are not webhooks. Path tricks are stopped by the tuple whitelists.
