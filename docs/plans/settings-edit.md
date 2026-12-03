# Plan: settings pages become editable

Spec: section 3a (config draft, owner confirms, version history). Rules: 3 (text is data), 9 (owner only), 14 (draft then confirm, never a direct write), 5 (owner waits, nothing applies unanswered).
Parent plan: the lead's approved "implement the approved settings edit screens" plan (Pen group "Settings edit states").

## Contract changes (top, for lead approval)
ONE, behaviour only, NO new field or model: `src/backoffice/contracts/config.py::apply_draft` learns to apply a service removal. **APPROVED by the owner and DONE in `contracts/config.py`.** Core-builder can rely on: `apply_draft(current, draft) -> BusinessConfig` (same signature). A services item `{"name": <exact name>, "remove": True}` deletes the service whose name matches case-insensitively and exactly (no alias match); a name already absent is skipped silently; other items still merge as before. If the services list would be empty it raises `ValueError("a draft cannot remove every service")` (whole draft aborted, caller keeps old config). Unapproved draft still raises `ValueError("draft not approved")`. Other services, hours, rules are untouched. The `onboarding/apply.py` fallback is NOT needed. See Decision 4 for the exact text. `FieldChange` keeps its shape (the removal rides in `value`, which is `Any`); `ConfigDraft`, `SETUP_FIELDS`, `PROTECTED_PATHS`, `BusinessConfig` and the kv keys in `contracts/db.py` are untouched. `contact` is already a SETUP_FIELD and carries `email`; we just stop taking it from the form.
Fallback with NO contracts edit (if the owner declines): core-builder defines `apply_draft` in `onboarding/apply.py` (the seam `core/executor.py` already calls as `ap.apply_draft`), which first removes the named services from a copy of the config and then delegates the remaining changes to the unchanged contract function. Same behaviour, same tests. Prefer the contracts edit: one merge function, not two.

**business_type (APPROVED by the owner and DONE in `contracts/config.py` and `config/business.example.yaml`).** `BusinessConfig.business_type: str = ""` (optional free text, default empty so old stored configs still load). It is in `SETUP_FIELDS`, so it changes only via an owner-approved draft or an undo (rule 14); it is NOT in `PROTECTED_PATHS`. Core-builder relies on: field name `business_type`; a `FieldChange(path="business_type", value="<str>", ...)` goes through `apply_draft` as a plain scalar (the generic `else` branch replaces the value; nothing else is touched). The contract enforces NO max length or trimming; onboarding must cap and strip it (suggest 60 chars) before building the FieldChange. `config/business.example.yaml` sets `business_type: Hair and beauty salon`. `store/config_loader.py` needs no code change (it merges every `SETUP_FIELDS` entry from the stored copy). Caveat: a DB already seeded before this change has stored `business_type == ""`, which overrides the yaml value until the owner sets it via a draft; a fresh DB gets the yaml value.

Two small additive code changes outside contracts need the owning builder (see core-builder step C2 and runtime-builder step R2). Both keep every existing call and test valid. Decision 4 adds more work for core-builder (C3) and runtime-builder (R3).

## Decision 1: reuse the onboarding staging API (yes, with one additive option)
Reuse `PUT /api/onboarding/{section}`, `POST /api/onboarding/submit`, `GET /api/onboarding/submit/status` and `GET /api/onboarding/state`. Do NOT add `/api/app/settings/{section}` PUT aliases.

Reasons:
- Validation (`validate_section`), the staging store, the hash-based double-click guard, supersede-other-pending-drafts, queued-delivery handling and `submit_status` already enforce rule 14 and are tested. A second write path doubles the surface that must never touch `store.save_config`.
- Settings page to section map: business -> `profile`, services -> `services`, hours -> `hours`, automation -> `rules`. Autonomy, Notifications, Telegram stay read-only (no Edit button; autonomy is rule-fixed, notifications out of scope per lead's open question 2).
- `GET /api/app/settings/{section}` stays a read-only view; the editor loads its starting values from it (it already has per-day hours and services).

The one gap: `submit_staged` sends EVERY staged section. A leftover staged section (from onboarding or an abandoned edit on another page) would ride along and the owner would approve changes the owner did not see on this Review screen. Fix, additive and optional:
- `onboarding/web.py`: `submit_staged(tools, sections: tuple[str, ...] | None = None)`; when given, only those sections are read in `_submit` (`staged = {k: v for k,v in staged_sections(tools).items() if sections is None or k in sections}`). The double-click hash then covers only that scope.
- `app.py`: `POST /api/onboarding/submit` accepts an optional JSON body `{"sections": ["profile"]}`; each entry must be in `web.SECTIONS`, else 422. No body means current behaviour (onboarding wizard unchanged).
Fallback if the lead rejects this: Review lists a "also pending from earlier" block built from `/api/onboarding/state` `staged` versus `config`. Worse; prefer the option above.

## Decision 2: business email is server-side only
- The owner is never shown an input for it, and a posted `email` is never used.
- `onboarding/web.py::_profile`: keep `email` in the allowed-keys set (older clients and staged blobs don't break) but ignore it: drop the `email` validation block and return `{"business_name","phone","address","signature"}` with no `email` key. The staged blob therefore never contains an email.
- `onboarding/web.py::changes_from_sections`: add param `google_email: str | None = None`. Contact dict becomes `{"email": google_email or cfg.contact.email, "phone": d.get("phone",""), "address": d.get("address","")}`. Compare with current contact as today; emit `add("contact", contact)` when different. If no Google account is linked, the existing email is kept (never blanked, never guessed). Reject a `google_email` that is not a single-`@` string without whitespace (reuse the removed check) and fall back to the existing email.
- `_submit`: read `tools.store.kv_get("google_account")` (strip, lowercase) and pass it in. kv value is written only by `monitor/google_link.py` after OAuth, not from any request body or email, so rule 3 holds.
- `monitor/views.py::build_settings` business: add `google_email` = `_google_account(tools)`; return `contact.email` removed from the editable fields (keep it out of `contact` or label it read-only). View and Review show "Business email: <google_email> (from your Google account)" as plain text, with "Connect Google to set it" when none.
- Remove the Business email field from `monitor/web/onboarding/profile.html` (runtime-builder).

## Decision 3: hours grouping is UI-only
- Payload stays `{"hours": {"mon":[{"open","close"}], ... "sun":[]}, "appointment_minutes", "buffer_minutes"}` per day, exactly what `_hours` validates. `changes_from_sections` already emits one change per differing day. No backend or contract change.
- Client model: `groups = [{days:[...], ranges:[...]}]`. Build from `d.days` by keying on `JSON.stringify(ranges)` (empty = Closed group). Order days mon..sun. Day chips are toggle buttons (`aria-pressed`); tapping a chip in a group moves that day into its own new row (same ranges, now editable independently); tapping a chip of a day in another group while a row is active moves it there; a group that becomes empty is removed. On Review/Send, expand: for each group, for each day assign a copy of the ranges; every one of mon..sun must appear exactly once (a day in no group is sent as `[]`, i.e. closed).
- View state merges groups ("Monday to Friday" for a consecutive run; otherwise "Monday, Tuesday, Wednesday, Friday" and "Thursday" on its own row).

## Decision 4: removing a service (BUILD; rule 14 holds)
Principle: a removal is explicit, named, shown to the owner, and applied only by Approve. A list that is merely shorter never deletes anything.

**How the staged section says it.** Not "the list is the full intended list" (the onboarding wizard stages a partial list against a config that already has services, so that reading would wipe them). Instead the staged `services` payload gets one optional key:
`{"services": [<kept and edited rows>], "removed": ["Haircut", ...]}`
- `removed` = exact names of services that exist in the live config at edit time and that the owner deleted. The Services editor computes it as (names loaded into the editor) minus (names still in rows). The wizard never sends it, so the wizard never removes.
- `onboarding/web.py::_services`: allow key `removed` (optional, default `[]`, max 50). Each entry: string, 1 to 80 chars, same character check as names, else `services.removed.<i>`. A name that also appears in `services` rows (case-insensitive) is a 422 on `services.removed.<i>` ("Keep it or remove it, not both."). Return `{"services": out, "removed": [clean names]}`. The "1 to 50 services" rule stays, so the owner can never end with zero services from the web (also guarded again at apply).
- `_count`/staging store: no change beyond the larger blob; the hash guard covers it.

**How it becomes a change.** `changes_from_sections`: after the existing add/update loop, for each name in `d.get("removed", [])` find the service by EXACT name, lowercased (not `find_service`, which also matches aliases; an alias must never delete another service). If found in `cfg` and not in the kept rows, `add("services", [{"name": <live name>, "remove": True}])`: one FieldChange per removed service (`_change` gives confidence 1.0, `source="text"`, no question, so `unresolved()` does not skip it). If not found (already gone) it is silently skipped: no change, no error. Rows never create a removal.
Nothing is deleted at this step; it only lands in the draft and the `config_draft` approval.

**How apply turns it into a delete (the contract change).** In `contracts/config.py::apply_draft`, services branch: for each item `s` in `ch.value`, if `s.get("remove") is True` then `by_name.pop(str(s["name"]).lower(), None)` and continue; otherwise the existing merge. After the loop, `if not data["services"]: raise ValueError("a draft cannot remove every service")` (the caller already catches and keeps the old config). Update the docstring "Never removes services or days" to "Removes a service only for an explicit {"name", "remove": true} item in an approved draft". Hours days are still never removed. Unresolved and protected rules unchanged. Whole-draft atomicity unchanged: any exception keeps the old config and `executor.py:656` logs `config_apply_failed` as today.
`ConfigVersion` already stores full `before`/`after`, so the undo path restores a deleted service with no change (tester verifies).
`onboarding/apply.py` re-exports `apply_draft`; `core/executor.py` and `onboarding/service.py` need no edits. `store/config_loader.py` needs no edit: it persists the whole validated config returned by `apply_draft` (builder confirms it does not re-merge services from yaml; if it does, that merge must not resurrect removed names, and that is a BLOCKING item to report).
The Telegram edit loop (`merge_changes`, `change_key`) keys a removal by the service name like an update; a removal and an update of the same name cannot both exist (Decision 4 validation), so no collision.

**How it is shown.**
- Telegram and web draft summary: `onboarding/draft.py::describe` for a services item with `remove` True returns `Removed: <name>` (e.g. `Removed: Haircut`), name via `clean_name`, no price or "(new)". Rendered through the existing `render_summary` bullets, so the owner sees it before replying `<id> 1`.
- Review screen (client-side, step R3): one line per removed service, `Removed: Haircut` (name and the old price in muted text, e.g. `Removed: Haircut (NGN 5,000)`), listed after added/changed services, with a "This stays removed until you add it again" note. Added and changed lines unchanged. A removal counts as a difference, so "Nothing changed" does not appear.
- Editing screen: Delete (trash icon) works on every row including existing ones; deleting the last remaining row is disabled with helper text "Keep at least one service". Deleting then re-adding the same name in one edit is a keep/update, not a removal (the editor recomputes `removed` from final rows).

**What happens to bookings, quotes, documents, approvals that mention the deleted service.**
- Stored rows are never rewritten or deleted: bookings, quotes, documents, audit_log and old approvals keep their stored service text and prices exactly as written.
- The price check and slot/duration lookup always use the LIVE config (`tools.config`). After deletion `find_service()` returns None for that name.
- Consequence for new work: a new email asking for the removed service is an unknown item, so rule 5 applies (ask the owner; never invent a price). A pending approval created BEFORE the deletion that is approved AFTER it is re-run through the self-check, whose price/service check now fails; it must not send and must go back to the owner as a problem. Core-builder confirms the self-check reads live config at action time (not a price captured at approval creation) and reports if it does not.
- Reminders for already booked appointments of the deleted service still fire (they use the booking row, not the price list). Reschedule of an existing booking uses the stored duration; if it needs the service duration and the service is gone, ask the owner.

## Steps

### Step C1/C2: core-builder (`src/backoffice/onboarding/`)
C1. Email (Decision 2): edit `_profile` and `changes_from_sections`, and `_submit` pass-through of `google_email`. Update module docstring line about staged values. Audit text for the submit unchanged.
C2. Scoped submit: `submit_staged(tools, sections=None)` and `_submit` filter as above; `submit_status` unchanged.
Done means: `python -m pytest -q -p no:cacheprovider tests/` for existing onboarding tests stays green; new tests in the list below pass; no call to `store.save_config` or `apply.approve` added in `onboarding/web.py`; a staged `email` in an old blob never reaches a change.
C3. Service removal (Decision 4): `_services` accepts and validates `removed`; `changes_from_sections` emits one `{"name","remove":True}` change per existing removed service; `draft.py::describe` renders `Removed: <name>`; confirm `store/config_loader.py` and `apply.py` persist the post-`apply_draft` config with no re-merge, and that the self-check uses live config. The contracts edit to `apply_draft` is made by the architect after the lead's OK (or, on the fallback, core-builder writes the wrapper in `onboarding/apply.py`).
Done means (C3): staged `removed` produces a draft only; `store.save_config` is untouched until Approve; no other service, no hours day, no rule changes on approve.
Pen frames: none (no UI).

### Step R1: runtime-builder, view (`monitor/views.py`)
`build_settings("business")`: add `google_email`; drop editable email as above. Other sections unchanged (they already return the data the editor needs). Remove or keep `edit_url`; the UI no longer renders it.
Done means: `GET /api/app/settings/business` returns `google_email` from kv `google_account` (null when unlinked); existing view tests still pass.

### Step R2: runtime-builder, API (`app.py`)
`POST /api/onboarding/submit` parses an optional `{"sections": [...]}` body (use `_json_body`; empty/absent = None), validates against `web.SECTIONS`, calls `web.submit_staged(tools, sections)`. Error mapping unchanged (409 telegram_not_connected, nothing_staged, nothing_changed). No new routes; no change to PUT or status.
Done means: wizard submit (no body) behaves as before; scoped body works; unknown section returns 422 with the generic envelope.

### Step R3: runtime-builder, settings UI (`monitor/web/app/app.js`, `app/settings-*.html`, `app/app.css`)
Replace `changeLine` and the read-only-only `renderSettings` with a small state machine per page: `view -> editing -> review -> waiting -> (view | error)`. Pages: business, services, hours, automation get Edit; autonomy, notifications, telegram do not. Use the page-to-section map above.
1. View: Edit button (pencil icon `i-pencil`) top right. Hidden/disabled while state is waiting.
2. Editing: labelled inputs (business: name, phone, address, signature; email shown read-only text; services: rows with add/delete, name, duration, price; hours: grouped rows with day chips, open/close inputs, add range up to 3 per row, a "Closed" toggle per row, appointment and buffer minutes; automation: follow-up days, max follow-ups capped at 2 with helper text, reminder hours). Banner "You are editing ...", Cancel (discard, back to view), Review changes.
3. Review changes: before/after list computed client-side from the view data versus the draft (one line per changed field, service, hours group), plus "Business email: from your Google account" line when it differs. Buttons: Back to editing, Send to Telegram. For services the PUT body is `{"services": [rows], "removed": [names deleted from the loaded list]}` and Review shows `Removed: <name>` lines (Decision 4). Send = `PUT /api/onboarding/{section}` then `POST /api/onboarding/submit` with `{"sections":[section]}`. If nothing differs, show "Nothing changed" and no Send.
4. Waiting for approval: after 200 `state: pending` show the banner and poll `GET /api/onboarding/submit/status` (about every 3 s, stop when the tab is hidden, `aria-live="polite"`). Page read-only, Edit dimmed. Show "Queued, will be delivered when you next message the agent" when `delivery == "queued"`. approved -> refetch settings, back to view with a success note; rejected/superseded -> back to view with "Not applied" note. On page load call status first so a reload during waiting re-enters Waiting.
5. Error: on 422 map `fields` keys (`services.0.price`, `hours.mon.0.close`, `follow_ups.after_days`, `business_name`...) to inline messages next to the control (and a banner "Check the highlighted fields", `role="alert"`); Review changes disabled while any field error is shown. On 409 `telegram_not_connected` show "Connect Telegram first" with a link to `/app/telegram`; on 409 `nothing_changed` back to view; on 5xx a retry banner keeping the draft. Never render the submitted value inside a message; all text via `textContent` (existing helpers `el`/`add`; no `innerHTML`).
Design rules: reuse tokens in `styles.css` and `app/app.css`; one accent only on the primary action; copy names "Edit", "Review changes", "Send to Telegram"; visible focus on chips, toggles, Edit; labels on every input; no motion except state change, none under `prefers-reduced-motion`; 390 px usable (chips wrap, Review stacks). Apply the formatting fixes listed in the parent plan (services column alignment and right-aligned price, Hours Sunday row, Autonomy equal-height columns, Automation limits rows).
Pen frames to match: `Settings / Business / Editing`, `Settings / Services / Editing`, `Settings / Hours and appointments / Editing` (one day different: Monday to Friday and Saturday share a row, one day split into its own row), `Settings / Automation / Editing`, `Settings / Review changes`, `Settings / Waiting for approval`, `Settings / Error`. If a page frame name differs in the Pen file, use the one in group "Settings edit states" and tell the lead.
Done means: each page switches state on click without a reload; nothing writes to config from the browser; a pending approval appears after Send and config is unchanged until approval; screenshots at 1440 and 390 px match the frames (lead checks).

### Step R4: runtime-builder, onboarding pages (`monitor/web/onboarding/profile.html`, `hours.html`)
Remove the Business email field and its JS read from `profile.html` (frames `Onboarding Desktop / 2`, `Mobile / 2`). `hours.html` follows the grouped-days design (Decision 3 client model, same payload) as shown in `Onboarding Desktop / 4` and `Mobile / 4`; the lead is updating those frames first, so start R4 hours only after the lead confirms they are updated and match the frames.
Done means: profile onboarding submits without `email`; wizard still reaches submit.

## Edge cases
- Rule 3/14: staged and posted values are data; only the Telegram Approve applies them. Error messages are fixed strings.
- Rule 9: web calls are session-protected (`require_api_session`); no change to Telegram owner check.
- Double click on Send: server hash guard returns the existing pending approval; UI treats it as pending.
- A second edit while pending: UI blocks (Edit dimmed). If a draft is superseded from elsewhere, status returns `superseded`.
- Telegram not connected: 409; Review stays, banner explains.
- Hours: day in two groups, or a group with zero days, is a client bug; Review disables Send. Overlap/closing-before-opening errors come from the server and map to the group's rows.
- Services: duplicate name -> `services.N.name`. Removal: see Decision 4 (explicit `removed`, applied only on Approve; stale name = no-op; last service cannot be removed; alias never deletes).
- Two removals while a draft is pending: the second Send supersedes the first (existing behaviour); status `superseded` shown.
- Rule 3: `removed` names are data; they only ever match an existing service name exactly and never touch rules, hours or other services.

## Test list for the tester (mocked; no live APIs)
1. `_profile` ignores a posted `email`; staged blob has no `email`; `changes_from_sections` sets `contact.email` from `google_email`; with `google_email=None` the current email is kept; a malicious `google_email` (no `@`, spaces) falls back.
2. `_submit` reads kv `google_account`; a staged old blob containing an `email` of someone else never changes `contact.email`.
3. Scoped submit: stage profile and services (services differing); `submit_staged(sections=("profile",))` creates a draft with only profile changes; no `sections` includes both; unknown section via the route returns 422.
4. Edit, stage, submit creates a pending `config_draft` approval and `store.save_config` is not called; config identical until `apply.approve`.
5. `submit_status` states: pending, approved (staging cleared), rejected, superseded, none.
6. Hours: grouped payload expands to seven day keys; Mon-Fri same plus Sat different yields correct per-day changes; one-day split yields exactly one differing day change; invalid range returns 422 with `hours.<day>.<i>.close`.
7. Validation errors return 422 envelope with `fields`, no submitted value echoed, and nothing is staged.
8. Max follow-ups above 2 rejected (rule 7).
9. Double Send returns the same approval id and sends one owner message.
10. `GET /api/app/settings/business` returns `google_email`; unlinked returns null; autonomy/notifications/telegram payloads unchanged and their pages contain no Edit control (static check of `settings-*.html` or JS state map).
11. Static checks: `app.js` settings code uses no `innerHTML`; profile.html has no `name="email"` input; unauthenticated PUT/POST get the session error.
12. Existing suites stay green (`tests/test_app_live.py`, onboarding tests).
13. Removal, staging: PUT services with `removed:["Haircut"]` and rows without it stages; a name in both rows and `removed` returns 422 `services.removed.0`; wizard payload without `removed` and with fewer rows than the config produces NO removal change (rule 14 partial update).
14. Removal, changes: `changes_from_sections` yields exactly one `{"name":"Haircut","remove":True}` change; an alias of another service in `removed` removes nothing; a name already absent yields no change and no error; confidence 1.0, no question.
15. Removal, apply: `apply_draft` on an approved draft deletes only Haircut, other services, all hours days, follow_ups and rules are byte-identical; a pending or rejected draft changes nothing; a draft that would leave zero services raises and the old config is kept; an unresolved or protected change is still skipped.
16. Removal, end to end: Send creates a pending `config_draft`, `store.save_config` not called and config still lists Haircut; Approve on Telegram applies, writes a `ConfigVersion` (before has Haircut, after not), audit row written; Reject or superseded leaves Haircut. Undo restores it.
17. Removal, display: summary text contains `Removed: Haircut`; Review markup for a removal has no `innerHTML` and renders the name via `textContent`.
18. Removal, aftermath: an existing booking and quote mentioning Haircut keep their stored text; a new booking request for Haircut after deletion goes to ask_owner (unknown item) with no invented price; a pending booking-approval for Haircut approved after deletion does not send and re-asks the owner; the booked appointment reminder still fires.
19. Scoped submit with `sections` omitted still sends all staged sections including a staged `removed` (wizard path unchanged).

## Open questions
1. RESOLVED: the owner approved the `apply_draft` contracts edit (Decision 4); it is done. No wrapper fallback.
2. Decided by the owner (no longer open): service delete is built; optional `sections` on submit approved; Hours onboarding follows grouped days once the lead updates the Pen frames; Notifications stay out of scope.
