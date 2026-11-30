# Review: m6-onboarding (static onboarding pages)

Plan: `docs/plans/m6-onboarding.md`. This review covers the uncommitted diff: `src/backoffice/app.py` (+17), `src/backoffice/monitor/web/styles.css` (+285), `src/backoffice/monitor/web/onboarding/*` (7 pages and `onboarding.js`), and `tests/test_onboarding_pages.py`.

Suite: `PYTHONPATH=src .venv/bin/python -m pytest -q tests` gives **930 passed** (194 of them are new onboarding tests).

## Verdict
The code is clean. Only the tester has BLOCKING findings: two tests in the new test file assert nothing, or almost nothing. The builder has no BLOCKING findings.

## Safety checklist (spec §7 / AGENTS.md)
- Rule 1 (pipeline), rule 2 (prices), rule 4 (delete or pay), rules 6 to 8 and 10 to 12: **pass, not applicable.** The pages are GET-only static files. They take no action, send nothing, write no audit row and read no store. `app.py:157-165` calls neither `get_store` nor `get_toolbox`.
- Rule 3 (query string is data): **pass.** In `onboarding.js:20-23, 92-96`, `state` and `reason` pass through `pick()` against lists built from the page's own `data-show` and `data-reason` attributes. Only the list entry is used. CSS selectors are built only from matched entries (`:60, :84-85`). The script has no `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write` or `eval`. Text writes use `textContent` and copy only from `data-*` attributes in the served HTML.
- Rule 13 (secrets): **pass.** The pages contain no token, key or `.env` value. The sample link `t.me/AgentwareBot?start=k7Q2x9mTb4` (`telegram.html:65`) is plain text in `<code>`, not an `href`. It is not a real start token. `AgentwareBot` appears nowhere else in the repo.
- Rule 14 (config only through an owner-confirmed draft): **pass.** The pages have no form, POST, upload, `type="file"`, `getUserMedia` or storage. Voice and image modes only switch which sample markup is visible.
- Rule 15 (webhooks): **pass.** The Twilio and Telegram webhook functions are unchanged. The diff to `app.py` only adds lines.
- Rule 9 and the Twilio/WhatsApp wording: **pass.** No page or the script contains "WhatsApp", "Twilio" or "whatsapp:".
- Path safety: **pass.** `app.py:163-165` checks the slug against `ONBOARDING_SLUGS` and builds the file name from the tuple entry. Probes: `/onboarding/%2e%2e` gives 404. `/onboarding/` and `/onboarding/review/` give a 307 redirect to the whitelisted path. Traversal variants give 404. POST gives 405. The routes come before the `/assets` mount.
- Existing routes: **pass.** No existing function body changed. The new generic CSS classes (`.field`, `.in`, `.tag`, `.small`, `.code`, `.callout`, `.vh`, `.skip`, `[hidden]`, `dl`, `fieldset` and others) do not overlap with `index.html`, `signin.html` or `signup.html`. A grep of those pages found no matches.
- Ownership: **pass.** Each file is in its owner's folder as the plan's table gives.

## BLOCKING

1. **tests/test_onboarding_pages.py:560-567** (owner: tester). This is the criterion 27 test for "no audit write after a page GET", and it asserts nothing. The store has `audit_rows()`, not `recent_audit`. So `before` is always `None` and the final `assert` never runs. A probe confirmed `hasattr(tb.store, "recent_audit") is False`.
   Fix: drop the `hasattr` guard and assert on real data:
   ```python
   before = len(tb.store.audit_rows())
   ...
   assert len(tb.store.audit_rows()) == before
   ```
   `make_app_client` patches `appmod.get_store` to `tb.store` (`tests/fakes.py:466`), so this is the right store.

2. **tests/test_onboarding_pages.py:544-546** (owner: tester). The Telegram webhook check accepts `(403, 404, 503)`. If someone deletes the route, the 404 still passes, so the criterion 26 and rule 15 guard is not really checked. A probe returns 403 with the fakes, and the plan says 403.
   Fix: `assert r.status_code == 403`.

## NIT

1. **onboarding.js:84-87** has a focus-loss bug. After a click, the script focuses the first `h2`, `button` or `a` in the new state, in document order, and it ignores elements that are hidden. On the Telegram page, "No, this is not me" calls `go("failed", true, "unconfirmed")`. The first match is then the "Link expired" `h2`, which is hidden because the reason is `unconfirmed`. The focus call does nothing, the clicked button becomes hidden, and keyboard focus drops to `<body>`.
   Fix: skip candidates with a hidden ancestor. Use `Array.prototype.find` over `querySelectorAll(...)` with `!el.closest("[hidden]")`. Or add `tabindex="-1"` to each failure-variant `h2` and query `[data-reason="<current>"] h2` first.

2. **styles.css:307 vs :444** leaves a gap in reduced motion. The switch knob has `transition: transform .15s` on `.sw input::after`. The reduce block `* { transition: none !important }` does not match pseudo-elements.
   Fix: change the selector at `:444` to `*, *::before, *::after`, or move the transition into the `prefers-reduced-motion: no-preference` block.

3. **onboarding.js:62-67** lets the timer steal focus with no user action. If you load `?state=voice-recording`, the interval runs. At 2:00 it calls `go("voice-recorded", true)`, which moves focus and announces with no user action.
   Fix: pass `byClick` through, so that `go("voice-recorded", byClick)` is used, or do not start the interval when the state comes from the query.

4. **services.html:56** has a dead control. The second "Add another service" button, in the filled state, has no `id="add-service"` and no `data-*` attribute, so it does nothing. "Send a test message" (`telegram.html:86`, `data-todo="send-test"`) and "Open Telegram again" also do nothing. That is acceptable for a sample, but the dead add-row button looks broken.
   Fix: give the add-row button a shared `data-add-service` attribute, change the JS to use it, or remove the button.

5. **onboarding.js:115-125**: "Copy link" has no fallback when `navigator.clipboard` is missing (an http origin other than localhost). Nothing happens. The plan asks for a "safe fallback".
   Fix: in the else branch, select the `<code>` text with `window.getSelection().selectAllChildren(src)`, so the user can press Ctrl+C.

6. Some copy was derived, not taken from the Pen frames (plan rule 6). The lead should approve it or send it back:
   - The image-filled banners ("Filled from an image", "Filled from your image…") and the "From image" tags.
   - The per-page voice prompts, image-reading text and image-failure text on `profile`, `hours` and `rules`.
   - "Playback is not part of this sample".

   These were adapted from the one `inputstates` frame and do not exist in the exports. They are reasonable, but they are new copy.

7. **welcome.html:43, review.html:43**: the skip link says "Skip to the form", but these pages have no form.
   Fix: "Skip to content".

8. The known capability claims are left as designed, and the builder already noted them:
   - "Saved just now" (`profile/services/hours/rules/review` footers).
   - "This page updates by itself" (`telegram.html:61`).
   - "Your setup is saved" (`telegram.html:93`).
   - "Drop a photo here" (`*.html` image-ready panels).

   On `review.html`, "Saved just now" also contradicts the sub-heading "Nothing is saved to your profile until you confirm". Resolve these when the pages are wired (TODO.md section 3). Note: a real web setup path needs the rule 14 exception that is listed as out of scope.

9. **services.html** filled state: in `image-filled`, the attention cards still show "Duration not mentioned" and the Hair Coloring value 2,000. Only the voice state has the "heard 2,000" reason. This is only sample consistency.

10. Telegram failure states and `voice-failed` / `image-failed` are reachable only through `?state=`. This is an observation, not a defect.

11. **onboarding.js:96-97**: on `welcome` and `review` there is no `data-default`, so the script sets `data-current="null"`. This is harmless. Guard it with `if (!states.length) return;` after `:75`.
