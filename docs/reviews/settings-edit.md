# Review: settings-edit

Plan: docs/plans/settings-edit.md. Scope: the uncommitted diff (app.py, contracts/config.py, monitor/views.py, monitor/web/app/*, monitor/web/onboarding/*, monitor/web/styles.css, onboarding/draft.py, onboarding/web.py, tests) plus the new tests/test_settings_edit.py.

Tests: full suite 2145 passed, 1 xfailed. To reproduce on this Linux box, run `env -u PYTHONPATH PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q -p no:cacheprovider tests/`. Without those settings the system ROS pytest plugins fail to import `lark`.

Result: 2 BLOCKING, 7 NIT.

## BLOCKING

1. **BLOCKING** `src/backoffice/onboarding/web.py:518` (core-builder)
   - Problem: staged sections are cleared only when the draft is `approved`. After a reject or supersede, the staged blob stays in kv, including any `services.removed: ["Haircut"]`.
   - Result: the next unscoped wizard submit (`POST /api/onboarding/submit` with no body) sends that rejected deletion again. The wizard Review (`onboarding.js` `render()`) does not list `removed`, so the owner never sees it on the web.
   - Telegram still shows "Removed: Haircut", so rule 14 is not directly broken. But a deletion the owner rejected coming back is a real correctness bug, and BLOCKING finding 2 below leads the owner straight into that path.
   - Fix: store `sections` (the scope actually submitted) in the `_SUBMIT` kv record. On every terminal state (approved, rejected, superseded), clear exactly those staged keys and no others.

2. **BLOCKING** `src/backoffice/monitor/web/app/app.js:1250` / `:1475` / `:1548` / `:1662` (runtime-builder)
   - Problem: after a 422, Review changes can stay disabled even when the owner has fixed the input. The only way out is Cancel, which throws the edit away.
   - `updateReviewBtn` disables Review while `ST.errors` has any key. `clearErr` only clears keys that are registered, and returns early without calling `updateReviewBtn`. Three cases get stuck:
     - (a) Server keys that are never registered stay forever: `hours.<day>` (overlap), `services.removed.<i>`, `services.removed`, and `_`.
     - (b) The services Delete handler (`:1475`) sets `ST.errors = {}` but never calls `updateReviewBtn()`, so the button stays disabled.
     - (c) Typing in an hours input clears `hours.<day>.<i>.<field>` and `hours`, but not `hours.<day>`.
   - Fix:
     - In the delete handler, call `updateReviewBtn()` after `paint()`.
     - In the hours input listener, also `clearErr("hours." + x)`.
     - In `updateReviewBtn`, count only keys that have a `ST.reg` slot. Loose keys show only in the banner and must not lock the button.

## NIT

3. **NIT** `src/backoffice/monitor/web/app/app.js:1122` (runtime-builder)
   - Problem: the services view still renders the "Add or change a service" link to `/onboarding/services` next to the new Edit button.
   - That gives two names for one action, and the plan says the UI no longer renders `edit_url`. It also sends the owner into the unscoped wizard path, which never sends `removed` and picks up leftover staged sections (see finding 1).
   - Fix: delete the link row. Edit is the only way in.

4. **NIT** `src/backoffice/monitor/web/app/app.js:1095`, `:1348`, `:1627` (runtime-builder)
   - Problem: the business email is shown inconsistently.
     - The view shows `contact.email` from config, while the editor and Review show `google_email`.
     - The server emits a `contact` change whenever the Google account differs from `contact.email`, but `reviewLines()` never lists it.
     - If only the email differs, Review says "Nothing changed" and hides Send, even though the server would send a change.
   - Fix: in the view, show `d.google_email || ct.email` labelled "from your Google account". In `reviewLines()`, add a `Business email: <old> to <new>` line when `google_email` is set and differs from `contact.email`.
   - Same issue in `src/backoffice/monitor/web/onboarding/onboarding.js:554`: the wizard Review shows `cfg.contact.email`, but submit uses the Google account. Show the Google account address there too.

5. **NIT** `src/backoffice/onboarding/draft.py:150` (core-builder)
   - Problem: in the Telegram edit loop, `{**ov, **nv}` keeps `remove: True` when the owner's correction for the same service is `{name, price}`. "Keep Haircut at 6000" therefore still deletes Haircut.
   - The summary honestly re-renders as "Removed: Haircut", so the owner does see it.
   - Fix: if `nv` has no `remove`, drop `remove` from the merged item, so the incoming change wins.

6. **NIT** `src/backoffice/monitor/web/app/app.js:1692` (runtime-builder)
   - Problem: on `approved`, the page renders the stale `settingsData` first and renders again when the refetch returns. The owner briefly sees "Your changes are applied." above the old values.
   - Fix: render only inside the refetch callback, and fall back to the old data only when the refetch fails.

7. **NIT** `src/backoffice/monitor/web/app/app.js:1656` (runtime-builder)
   - Problem: the `sendDraft` promise chain has no rejection handler. If a render throws, `ST.sending` stays true and Send stays disabled until reload.
   - Fix: add a final `.catch` (or `.then(null, fn)`) that sets `ST.sending = false` and shows the retry box.

8. **NIT** `src/backoffice/monitor/web/app/app.js:1348` (runtime-builder)
   - Problem: Review compares against `ST.base`, the snapshot taken when Edit was clicked. The server compares against the live config at submit time.
   - If a Telegram-approved draft lands while the owner is editing, the full-section payload can revert that change, and the web Review won't show it. Telegram does.
   - Fix: refetch `/api/app/settings/<section>` when Review opens and rebase, or show the server's `changes` count after Send.

9. **NIT** `src/backoffice/onboarding/web.py:518` (core-builder)
   - Problem: on `approved`, every staged section is cleared, including unrelated wizard input that was not in the scoped draft.
   - Fix: the same scoped clear as finding 1.

## Checked and clean

- **Rule 14:** no direct config write from the web.
  - `onboarding/web.py` still never calls `store.save_config` or `apply.approve`.
  - The settings UI only does `PUT /api/onboarding/{section}` and then `POST /api/onboarding/submit`, which creates a pending `config_draft` on Telegram.
  - A partial update never wipes anything: rows never create a removal. Only an explicit `removed` name that exactly matches an existing service does, and never by alias. The wizard sends no `removed`.
  - Service delete happens only in `apply_draft` on an approved draft. A draft that would leave zero services raises `ValueError` and the old config is kept. Covered by test_13 to test_16 and test_19.
- **Scoped submit:** `sections` is validated against `web.SECTIONS` (422 otherwise). A request with no body still behaves as before, because `_json_body` returns `{}`. The settings page always sends `{"sections":[section]}` right after a PUT of that section, so unseen staged sections are not included.
- **Business email cannot come from user input:**
  - `_profile` ignores a posted `email`, and the staged blob has no email.
  - `changes_from_sections` takes the email only from kv `google_account`, which is written only by `monitor/google_link.py` after OAuth. It is validated by `_valid_email`, and the old email is kept when no account is linked.
  - Old staged blobs that contain an email are ignored.
- **Rule 3:** `removed` names only ever match an existing exact name. Extraction from photo or voice (`extract.py::_service_change`) builds typed fields and cannot emit `remove`.
- **Rules 12 and 15:** unchanged. `app.py` changes only the submit handler, and the webhook, signature and pause code are untouched.
- **Rule 13:** no secrets in the code, tests or fixtures.
- **XSS:** no `innerHTML`, `outerHTML` or `insertAdjacentHTML` in `app.js` or `onboarding.js`. All text goes through `textContent` (`el` helpers). Error messages are fixed server strings and never echo submitted input.
- **Waiting and poll:** the page cannot apply anything twice. The UI never applies anything; apply happens only through the owner's Telegram Approve, and the server hash guard returns the existing pending approval on a double Send.
  - A reload re-enters Waiting through `checkStatus` on first load.
  - The `none`, `rejected`, `superseded` and `approved` states all leave Waiting.
  - Polling skips while the tab is hidden and resumes on `visibilitychange`.
  - Pending with no owner answer waits indefinitely, which is intended by rule 5.
- **Copy:** sentence case throughout. "Edit", "Review changes", "Send to Telegram", "Back to editing" and "Cancel" are used consistently, apart from the extra link in finding 3.
- **AI attribution:** no Co-Authored-By, Claude or "Generated with" strings in the changed code, comments, tests or plan.
- **Ownership:** each changed file sits in its owner's folder. The `contracts/config.py` edit was approved in the plan. `agentware_frontend.pen` (the design file) is also modified and is not in the ownership table. The lead should confirm that is intended.

## Round 2

Scope: the round 1 fixes in the current uncommitted diff (`onboarding/web.py`, `onboarding/draft.py`, `monitor/web/app/app.js`) and the new `test_r1_*` tests in `tests/test_settings_edit.py`.

Tests: full suite 2152 passed, 1 xfailed (run with `env -u PYTHONPATH PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q -p no:cacheprovider tests/`).

Result: 0 BLOCKING, 5 NIT. Clean to close.

### Round 1 findings

| # | Status | Notes |
| --- | --- | --- |
| 1 BLOCKING | Fixed | `_SUBMIT` now stores `sections` (section -> exact raw kv string sent). `_clear_decided` runs on every non-pending state (approved, rejected, edited/superseded) from `submit_status` and at the start of every `_submit`. Covered by `test_r1_rejected_*`, `test_r1_superseded_*`, `test_r1_staged_value_changed_after_submit_is_kept`, `test_r1_clearing_touches_kv_only_*`. |
| 2 BLOCKING | Fixed | `updateReviewBtn` counts only keys with a `ST.reg` slot (`app.js:1245`). The delete handler calls `updateReviewBtn()` (`:1473`). The hours input clears `hours.<day>` (`:1546`). |
| 3 NIT | Fixed | The "Add or change a service" link is gone. |
| 4 NIT | Partly fixed | Settings view and `reviewLines()` now use `google_email` (`app.js:1095`, `:1352`). The wizard Review in `onboarding.js:554` still shows `cfg.contact.email`. See R2-1. |
| 5 NIT | Fixed | `draft.py:151` drops `remove` when the correction has none. Covered by `test_r1_price_correction_drops_remove_flag`. |
| 6 NIT | Deferred | `checkStatus` still renders stale data before the refetch (`app.js:1685-1690`). Cosmetic. |
| 7 NIT | Deferred | `sendDraft` has no final rejection handler. `call()` never rejects (fetch errors resolve to `{status:0}`), so only a render exception can strand `ST.sending`. Low risk. |
| 8 NIT | Deferred | Review still compares against the Edit-time snapshot. Telegram's summary is authoritative. |
| 9 NIT | Fixed | The clear is scoped to the sections that were sent. |

### Regression check on `_clear_decided` (`onboarding/web.py:446`)

- **Can it clear a section the owner has not seen?** No. It clears only keys in `sub["sections"]`. That map is built from the scope-filtered `staged` dict, so a scoped settings submit records only its own section. Each key is cleared only if its kv value is still byte-identical to what was sent. Every stage writes a fresh `saved_at`, so newer staging always survives.
- **Can it drop a pending draft's staged data early?** No. It returns early while the approval is `pending`. On `edited` (superseded), the data lives in the successor draft or the owner was told "Not applied". Once an approval exists, the staged kv is not needed to apply anything.
- **Can it fail to clear on approve?** Only lazily. The clear happens on the next status GET or the next submit, and `_submit` calls `_clear_decided` before it reads staged data, so a decided draft can never be re-sent. The approval `decision` literal is `pending|approved|edited|rejected`, so every non-pending value is covered.
- **Rule 14:** still kv only. `test_r1_clearing_touches_kv_only_never_save_config` asserts `save_config` is never called.

### NIT

R2-1. **NIT** `src/backoffice/monitor/web/onboarding/onboarding.js:554` (runtime-builder)
   - Problem: the wizard Review still shows `cfg.contact.email`, but submit uses the linked Google account. This is the remaining half of round 1 NIT 4.
   - Fix: show the Google account address (from the status/config payload) when linked. Otherwise show `cfg.contact.email`.

R2-2. **NIT** `src/backoffice/monitor/web/onboarding/onboarding.js:557` (runtime-builder)
   - Problem: the wizard Review still does not list `st.services.data.removed`.
   - Decided drafts can no longer bring a removal back. But a settings-page staging that never reached a draft (the PUT succeeded, then submit failed or the tab closed) can still ride along on a later unscoped wizard submit without being shown on the web. Telegram still shows "Removed: X", so rule 14 holds.
   - Fix: render a "Removed: <name>" row for each staged `removed` name.

R2-3. **NIT** `src/backoffice/onboarding/web.py:450` (core-builder)
   - Problem: `sub.get("cleared")` is checked but never written, so it is dead code.
   - Fix: drop the check, or write `cleared: true` back to `_SUBMIT` after clearing to save repeat kv reads on every poll.

R2-4. **NIT** `src/backoffice/onboarding/web.py:534` (core-builder)
   - Problem: `_raw_sections` re-reads kv after `notify_owner`, not at the moment `staged` was read. A PUT landing in that window gets recorded as "sent" and is cleared on decision even though it was never in the draft. The window is milliseconds with a single owner.
   - Fix: capture the raw strings in `_submit` before building changes (read raw once, derive `staged` from it).

R2-5. **NIT** `src/backoffice/monitor/web/app/app.js:1252` (runtime-builder)
   - Problem: once all registered errors are cleared, the banner stays visible if a loose key (`_`, `hours.<day>` with no slot, `services.removed`) remains. That is correct, but the banner text was set from the old error set.
   - Fix: none needed before the deadline. Optionally recompute the banner text in `clearErr`.

### Ownership

Still unchanged: `agentware_frontend.pen` is modified and is not in the ownership table. The lead should confirm it is intended.

## Round 3

Scope: the `business_type` field (`contracts/config.py`, `config/business.example.yaml`, `onboarding/web.py`, `onboarding/draft.py`, `monitor/views.py`, `app.js`, onboarding `profile.html`/`onboarding.js`), the `.fgrid` settings view, the inline hours editor (`app.css`, `styles.css`), and the related test edits. Plan: `~/.claude/plans/i-want-you-to-bubbly-fern-*.md`.

Tests: full suite 2182 passed, 1 xfailed (re-run by the reviewer with the same command as above).

Result: 0 BLOCKING, 4 NIT. Clean to close.

### Safety checks

- **Rule 14 (draft only):** `business_type` reaches config only through `apply_draft` on an approved `ConfigDraft`. `onboarding/web.py` stages to kv and emits a `FieldChange` from `changes_from_sections` (`web.py:377-379`). Nothing writes it directly. It is in `SETUP_FIELDS` and the import-time assert `not set(SETUP_FIELDS) & PROTECTED_PATHS` (`config.py:172`) still holds. `test_settings_edit.py:857` checks this too.
- **Missing or empty never wipes:** `_profile` stages the field only when it is non-empty after strip (`web.py:109-115`). `changes_from_sections` emits a change only for a non-empty value that differs from the current one (`web.py:378`). `test_settings_edit.py:800-812` covers `{}`, `None`, `""` and whitespace. `apply_draft` uses plain assignment for a string, which is correct for a scalar.
- **Old-DB empty override:** a stored config saved before this change has no `business_type`, so the model default `""` wins over the yaml value. This happens in both `load_or_seed_config` and `apply.current_config`. It is consistent with "stored copy owns setup fields" and does not wipe anything the owner set. `test_settings_edit.py:862-868` pins it. Acceptable. Existing demo DBs will show the type as empty until the owner sets it (see R3-3).
- **Rule 3 / LLM exposure:** `business_type` does not reach any LLM prompt or any customer email. The only readers are `config_view`, `build_settings`, `draft.describe` (Telegram draft text, through `_short`, which strips control characters and masks secrets; the Telegram sender escapes it as with the other profile fields, see `test_b2_*`), and the web UI. There is no prompt and no email body, so no prompt escaping is needed today. Input is capped at 60 characters with no control characters (`web.py:110`). If it is ever added to a prompt or an email, it must go in as delimited data with that same 60-character cap, like `business_name`.
- **No innerHTML:** no `innerHTML`, `outerHTML`, `insertAdjacentHTML` or `document.write` in `app.js` or `onboarding.js`. `kv()` (`app.js:338`) and `field()` use `el()` / `.value` / text nodes.
- **Secrets / attribution:** none in the changed files, tests or plan.
- **`tests/test_contracts.py` edit:** legitimate. The test pins the exact `SETUP_FIELDS` tuple, and the plan-approved contract change adds `business_type`. The disjointness and timezone/currency assertions are unchanged. The `test_app_live.py` removal of "Business type" from the banned-copy list is also legitimate, because the field now exists.
- **Ownership:** each file is in its owner's folder. `agentware_frontend.pen` is still modified and outside the table. The lead should confirm it is intended (plan step 4 says the lead edits it).

### ConfigExtraction gap

`ConfigExtraction` has no `business_type`, so an owner's free-text, voice or photo setup on the owner channel cannot set it. Only the web profile/settings path can. This does not matter for safety: the field is display-only and no step of the agent uses it. It is a small feature gap, not a rule gap. It is safer this way (one fewer LLM-extracted field). Leave it for after the deadline unless the demo script has the owner say "we're a barber shop" by voice.

### NIT

R3-1. **NIT** `src/backoffice/monitor/web/app/app.js:1366` (runtime-builder)
   - Problem: if the owner clears Business type in Settings edit, Review shows "Business type: X to empty". The server silently ignores the empty value (by design, it never wipes), so Review promises a change that never happens. If that is the only change, submit returns `nothing_changed`.
   - Fix: in `reviewLines`, skip the business_type line when `dr.business_type.trim()` is empty. Optionally add helper text: "Leave it as is to keep the current type."

R3-2. **NIT** `src/backoffice/monitor/web/app/app.js:1411` (runtime-builder)
   - Problem: the Settings edit input for business_type has no `maxlength`. The onboarding page has `maxlength="60"`. The server returns a field error, so this is only UX.
   - Fix: pass a max length through `field()` (`inp.maxLength = 60`).

R3-3. **NIT** `src/backoffice/store/config_loader.py:55` (runtime-builder; behaviour only, no change required)
   - Problem: existing demo DBs show an empty business type even though the yaml has "Hair and beauty salon". This is expected given the stored-wins rule.
   - Fix: none in code. Before recording, set it once through Settings and approve on Telegram, or use a fresh DB.

R3-4. **NIT** `src/backoffice/onboarding/web.py:109` (core-builder)
   - Problem: once set, `business_type` can be replaced but never cleared, from any channel. This is consistent with rule 14 ("never wipes"), but it is undocumented in the UI.
   - Fix: none before the deadline. If clearing is wanted later, add an explicit "clear" flag that goes through the draft, like service `remove`.
