# Plan: m6-landing (landing, Sign in and Sign up pages)

Approved parent plan: `/home/rbj/.claude/plans/do-you-understand-the-crispy-treasure-of-f76db49f-3295-4454-bc59-ec0d84dc1f91.md`. Follow it.

## Contract changes
None. This task changes no file in `src/backoffice/contracts/`.

## Goal
Serve three static HTML pages from the FastAPI app: the landing page, the Sign in page and the Sign up page. The pages are public. The pages do not read the store. The pages do not change any existing route.

Spec sections: none change. AGENTS.md rules 3, 12, 13 and 15 stay true (see Rules).

## Design source
Design frames in `agentware_frontend.pen`:

| Page | Frame name | Node id |
| --- | --- | --- |
| Landing (desktop) | `Landing / Desktop` | `qmfCj` |
| Landing (mobile, 390 px) | `Landing / Mobile` | `E63CPz` |
| Sign in | `Auth / Sign in` | `kQrcI` |
| Sign up | `Auth / Sign up` | `Khws0` |

The Pen file is encrypted. The builder has no Pencil tools. The lead exported the design to this folder:
`/tmp/claude-1000/-home-rbj-Documents-Projects-Agent-ware-submission/f76db49f-3295-4454-bc59-ec0d84dc1f91/scratchpad/design-ref/`

| File | Content |
| --- | --- |
| `landing-desktop.html` | HTML and CSS export of the desktop landing |
| `landing-mobile.html` | HTML and CSS export of the mobile landing |
| `auth-signin.html` | HTML and CSS export of Sign in |
| `auth-signup.html` | HTML and CSS export of Sign up |
| `png/qmfCj.png` | screenshot, desktop landing |
| `png/E63CPz.png` | screenshot, mobile landing (390 px) |
| `png/kQrcI.png` | screenshot, Sign in |
| `png/Khws0.png` | screenshot, Sign up |

The builder reads these files by path with Read. Use the HTML exports for copy, tokens, sizes and structure only. The exports use absolute positions. Do not ship an export. Hand-write semantic, responsive HTML. Use the PNG files to check the result.

If a file is missing, the builder stops and reports. The builder does not invent copy or tokens.

The design is fixed. The builder does not redesign it.

## Files and owners

| File | Owner | Action |
| --- | --- | --- |
| `src/backoffice/monitor/web/index.html` | runtime-builder | create |
| `src/backoffice/monitor/web/signin.html` | runtime-builder | create |
| `src/backoffice/monitor/web/signup.html` | runtime-builder | create |
| `src/backoffice/monitor/web/styles.css` | runtime-builder | create |
| `src/backoffice/app.py` | runtime-builder | add routes and one mount only |
| `tests/test_landing.py` | tester | create |
| `docs/reviews/m6-landing.md` | reviewer | create |
| `TODO.md` | docs-writer | update after each HTML file |

`guard_paths.py` already allows these paths. No guard change is needed.

### File layout
```
src/backoffice/monitor/web/
  index.html    landing: Nav, Hero, Works With, How It Works, What It Does, Safety, Dashboard, Final CTA, Footer
  signin.html   Sign in card
  signup.html   Sign up card
  styles.css    tokens, layout, components, one mobile breakpoint
```

Use semantic elements: `header`, `nav`, `main`, `section`, `footer`. Do not ship the Pen `html-css` export as is. The export uses absolute positions. Write responsive markup by hand.

## Route table (app.py)

| Method | Path | Auth | Response | Status |
| --- | --- | --- | --- | --- |
| GET | `/` | none | `web/index.html` as `text/html` | new |
| GET | `/signin` | none | `web/signin.html` as `text/html` | new |
| GET | `/signup` | none | `web/signup.html` as `text/html` | new |
| GET | `/assets/*` | none | `StaticFiles` mount of `web/` | new |
| GET | `/health` | none | unchanged | existing |
| GET | `/audit` | `require_token` | unchanged | existing |
| POST | `/pause`, `/resume` | `require_token` | unchanged | existing |
| GET | `/monitor` | `require_token` | unchanged | existing |
| POST | `WEBHOOK_PATH` (`/webhooks/twilio/whatsapp`) | Twilio signature | unchanged | existing |

Implementation notes for the builder:

1. Build the folder path from `Path(__file__).parent / "monitor" / "web"`. Do not use the current working directory.
2. Add the three page routes with `FileResponse` (media type `text/html`). Do not add `Depends(require_token)`.
3. Mount `StaticFiles(directory=WEB_DIR)` at `/assets`. Add the mount after all existing routes.
4. The mount path `/assets` does not match any existing path. This prevents route shadowing.
5. Do not edit the body of `require_token`, `monitor`, `_switch`, `twilio_webhook` or any other existing function.
6. Pages load the style sheet from `/assets/styles.css`.
7. The mount also serves the three HTML files under `/assets/`. This is allowed. The files are public and static.
8. The repo has no `pyproject.toml`. The app runs with `PYTHONPATH=src`. No packaging step exists.

## Link map

| From | Element | To |
| --- | --- | --- |
| Landing nav | Sign in | `/signin` |
| Landing nav | Sign up | `/signup` |
| Landing nav | Dashboard | `/monitor` |
| Landing nav | product name or logo | `/` |
| Landing hero and Final CTA | primary button | `/signup` |
| Landing hero and Final CTA | secondary button | `/signin` |
| Landing footer | product name | `/` |
| Sign in page | back link and logo | `/` |
| Sign in page | "Create an account" link | `/signup` |
| Sign up page | back link and logo | `/` |
| Sign up page | "Sign in" link | `/signin` |
| Sign in and Sign up | Google button | `#` (placeholder) |

`/monitor` needs the token. The browser shows its login prompt. This is the expected behavior.

Landing anchor links (for example `#how-it-works`) point to ids on the same page. Each id must exist.

## Rules for the pages

1. Pages are static. No server-side template. No JavaScript is required for any content.
2. Pages do not call the store. `app.py` page routes do not call `get_store()`.
3. Pages contain no secret, no token and no value from `.env`.
4. Pages load no external resource. No CDN. No web font. No external script, style sheet, image or iframe. No `http://` or `https://` in `src`, `href` (except documented placeholders), `@import` or `url()`.
5. Use a system font stack in `styles.css`.
6. Use inline SVG for every icon. Use lucide shapes as in the Pen file. Add `aria-hidden="true"` to decorative icons.
7. Label all sample data "Design sample data" in a visible place near the data.
8. The Google buttons are placeholders. Use `href="#"` and `data-todo="connect-auth"`. Do not add a handler. Do not add an OAuth URL.
9. Do not set cookies. Do not add sessions. Do not add auth code. Do not add a form that posts to the server.
10. Colors use CSS variables that mirror the Pen variables: `--bg:#FAF8F5; --surface:#FFFFFF; --border:#E7E2DA; --text:#1F1B16; --muted:#6B6358;` and the `--acted-*`, `--asked-*`, `--paused-*`, `--failed-*`, `--neutral-*` sets. Read the exact values for the sets from the design source.
11. The product name is the placeholder "Back-Office Agent". Put it in as few places as possible so one edit can rename it.
12. Do not claim a capability the product lacks. Marketing copy follows the Pen file. If a Pen sentence claims a feature that `docs/STATUS.md` lists as untested, tell the lead in the report. Do not change the sentence.
13. Page text is data only. No page shows email content or any user input. This keeps rule 3 true.
14. Keep one mobile breakpoint, matched to the 390 px mobile design. Use `@media (max-width: 640px)`. The landing page uses one column below it. The auth card is 440 px wide on desktop and fits the viewport on mobile.
15. Motion is small. Respect `prefers-reduced-motion`.

Documentation notes and code comments follow ASD-STE100. Marketing copy stays as designed.

## Builder instructions (runtime-builder)

Do these steps in order.

1. Read `AGENTS.md`.
2. Read `/home/rbj/.claude/plugins/cache/claude-plugins-official/frontend-design/1.1.1/skills/frontend-design/SKILL.md`. You have no Skill tool. Read the file by path. Follow it for type, spacing, hierarchy, restraint with motion and a non-generic result. The Pen design stays fixed.
3. Read the design files listed in "Design source". View each PNG.
4. Write `styles.css` with the tokens and shared components (Button Primary, Button Secondary, Button Ghost, Badge).
5. Write `index.html`. Report to the lead. The lead then asks docs-writer to update `TODO.md`.
6. Write `signin.html`. Report. The lead asks docs-writer to update `TODO.md`.
7. Write `signup.html`. Report. The lead asks docs-writer to update `TODO.md`.
8. Edit `src/backoffice/app.py` to add the routes and the mount from the route table.
9. Run `python -m pytest`. The existing suite must stay green.
10. Run the app. Open `/`, `/signin` and `/signup` at 1440 px and at 390 px. Compare with the Pen frames.
11. Report: files changed, pass or fail, and any blocker. Keep the report short.

Done means: the three pages and the style sheet exist, the routes work, the existing tests pass, and no rule above is broken.

## Edge cases

- `MONITOR_TOKEN` unset: the three pages and `/assets/*` still return 200. `/monitor`, `/audit`, `/pause` and `/resume` return 503, as before.
- Path traversal on `/assets/../app.py`: the mount must not serve files outside `web/`. `StaticFiles` blocks this. The tester checks it.
- HEAD and POST on the page routes: POST returns 405.
- A missing asset such as `/assets/nope.css` returns 404.
- Pause flag (rule 12): the pages are not outgoing actions. The pause flag does not affect them.
- Twilio webhook (rule 15): the webhook route and its signature check stay as they are.

## Acceptance criteria

The tester turns each item into a test in `tests/test_landing.py`. Use `make_app_client` from `tests/fakes.py`. Mock everything. No network.

1. `GET /` returns 200 with content type `text/html` and no token.
2. `GET /signin` returns 200 with content type `text/html` and no token.
3. `GET /signup` returns 200 with content type `text/html` and no token.
4. `GET /assets/styles.css` returns 200 with content type `text/css` and no token.
5. With `MONITOR_TOKEN` unset, criteria 1 to 4 still return 200.
6. Without a token, `GET /monitor` returns 401. Without a token, `GET /audit` returns 401. Without a token, `POST /pause` returns 401. Without a token, `POST /resume` returns 401. The pause flag stays unchanged.
7. With the correct token, `/monitor`, `/audit`, `/pause` and `/resume` still return 200. The monitor still shows the queue and approvals. (Reuse the checks in `tests/test_m2_monitor_auth.py`. Do not edit that file.)
8. `GET /health` still returns 200 with the body `{"ok": true}`.
9. `POST` to the Twilio webhook path with no signature still returns 403 or 503 as before. The pages do not change it.
10. `POST` to `/`, `/signin` and `/signup` returns 405.
11. No page contains `src=`, `href=`, `@import` or `url(` that points to `http://`, `https://` or `//`. The same check covers `styles.css`.
12. No page loads a script from outside the origin. No page has an `<iframe>`. No page has `<link rel="stylesheet">` other than `/assets/styles.css`.
13. Every internal link in the link map resolves. The tester collects each `href` that starts with `/`. Each target returns 200, or 401 for `/monitor`. No target returns 404 or 500.
14. Each `#fragment` link on a page matches an `id` on the same page. The Google button `href="#"` is excluded.
15. Each Google button has `href="#"` and `data-todo="connect-auth"`. `signin.html` and `signup.html` each have one.
16. No page has a `<form>` with an `action`. No `Set-Cookie` header is present in any page response.
17. The landing page contains the text "Design sample data". The two auth pages need it only if they show sample data.
18. No page contains a value of any variable in `.env`, the strings `MONITOR_TOKEN`, `TWILIO_AUTH_TOKEN`, `OPENAI_API_KEY`, or the pattern `sk-`.
19. Each page has `<html lang="en">`, a `<meta name="viewport" content="width=device-width, initial-scale=1">` tag and a non-empty `<title>`.
20. Each page has exactly one `<h1>`. Headings do not skip a level.
21. Each `<img>` has an `alt` attribute. Each inline `<svg>` is either `aria-hidden="true"` or has an accessible name (`role="img"` with `aria-label`, or a `<title>`). Each icon-only link or button has an `aria-label`.
22. Each form control on the auth pages has a label. Each page has landmark elements: one `<main>`, and a `<nav>` on the landing page.
23. `styles.css` defines a visible focus style: it contains `:focus-visible` with an outline or box-shadow. It does not set `outline: none` without a replacement.
24. `styles.css` contains one `@media (max-width: 640px)` block, and it contains `prefers-reduced-motion`.
25. Text and background color pairs in the main tokens meet WCAG AA contrast (4.5:1 for body text). The tester computes the ratio for `--text` on `--bg`, `--text` on `--surface`, and `--muted` on `--bg`. Any failing pair is a finding for the reviewer.
26. `GET /assets/../src/backoffice/app.py` and `GET /assets/%2e%2e/app.py` do not return source code (404 or 400).
27. The full suite `python -m pytest` passes.
28. The mobile breakpoint matches the 390 px frame. The `max-width` value in the `@media` block is at least 390 px and not more than 640 px. The builder confirms in the report that the page fits 390 px without horizontal scroll.

Total: 28 criteria. Criteria 21 to 25 are static HTML and CSS checks. Parse with the standard library (`html.parser`) or a regex. Add no new dependency without telling the lead.

## Order of work

| Step | Agent | Task |
| --- | --- | --- |
| 0 | lead | Approve this plan. Keep the design export folder in place until the build ends. |
| 1 | docs-writer | Create `TODO.md` (parent plan, Step 0). |
| 2 | runtime-builder | Build `styles.css`, `index.html`, `signin.html`, `signup.html`, then the `app.py` routes. |
| 2a | docs-writer | After each HTML file, update `TODO.md`: tick the item and add new frontend and backend notes. |
| 3 | tester | Write `tests/test_landing.py` from the criteria. Run the full suite. Report failures to the lead. |
| 4 | reviewer | Write `docs/reviews/m6-landing.md` in STE. Check public exposure, route shadowing, XSS-free static content, copy that claims missing capabilities, fidelity to the Pen frames, and use of the `frontend-design` guidance. |
| 5 | lead | Send BLOCKING findings to runtime-builder (max 2 rounds). Update `docs/STATUS.md`. |

## Out of scope (follow-up, listed in TODO.md)
- Google OAuth web flow for Sign in and Sign up.
- Sessions and cookies that replace the `MONITOR_TOKEN` prompt.
- Web onboarding pages.
- A redesigned `/monitor` page.
- Mobile Pen frames (the lead designs them in the Pen file).
