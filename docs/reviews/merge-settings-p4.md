# Review: merge of settings-edit (2fcfa6f) onto exec-p3 / exec-p4 (e592cc8)

Scope: `git diff 7863777 2fcfa6f` read against the merged master. Files checked: `app.py` (onboarding routes),
`onboarding/web.py`, `onboarding/draft.py`, `contracts/config.py`, `monitor/views.py`, the new JS.
Lead's run: 2438 passed / 1 skipped / 1 xfail; official Trap Pack 20/20.

Result: **0 BLOCKING, 3 NIT.**

## The five questions

1. **Can a web settings route write the blocklist or a DRAFT_FORBIDDEN / PROTECTED_PATHS field? No.**
   There are three layers. (a) `_check_keys` in each `_profile/_services/_hours/_rules` validator accepts only a fixed key set, and none of those keys is blocklist, trust, autonomy, rate limit, demo_mode, ai_disclosure or assistant_name. (b) `changes_from_sections.add()` (`onboarding/web.py:369`) drops any path that is in `PROTECTED_PATHS`, in `DRAFT_FORBIDDEN`, or not in `SETUP_FIELDS`. (c) `apply_draft` (`contracts/config.py:195`) skips the same set again. The new `{"remove": true}` service flag reaches a change only from the web `removed` list (exact live name, never an alias). LLM extraction (`extract.py`) never emits it, and `merge_changes` removes the flag when an item is edited.

2. **Are web config writes authorised and gated by an owner-confirmed draft? Yes. No route writes config directly.**
   `PUT /api/onboarding/{section}` and `POST /api/onboarding/submit` need a session (`require_api_session`). They write only kv staging and add a hash-bound `config_draft` approval (`build_approval` → `bind`, P3). The live config changes only when the owner approves on the owner channel, through `execute()` `config_change` with the CAS claim (`executor.py:~690`). The web decide route refuses `config_draft` (`app.py` `_decide_sync`: "use_telegram"). So no web proof is needed and `_web_scope` correctly isn't used here: nothing executes on the web side. `submit_status` GET clears only kv (`_clear_decided`) and never touches config (tests r1/n6).

3. **Do settings edits interact correctly with pending approvals (P3)? Yes.**
   Staleness is checked lazily at approve time against live config, so it doesn't matter which route changed the config. A changed price leads to supersede plus a fresh card (P3 test 5). A deleted service closes the old approval as `superseded` with no successor, the owner is told, and nothing is sent (`test_settings_edit.py::test_18_pending_booking_approved_after_deletion_does_not_send`). Stored bookings and quotes keep their text, and reminders still fire (test_18 others). `apply_draft` refuses to remove the last service.

4. **Is `business_type` safe from email or LLM content? Yes.**
   It is written only by the web profile form (1–60 chars, `_text` char checks) through an owner-approved draft, and by undo. No extractor emits it, and nothing reads it into any prompt (a grep of `core/` finds no use). It is display-only.

5. **Any secrets or unescaped HTML in the new JS? No.**
   The added JS has no `innerHTML` / `outerHTML` / `insertAdjacentHTML` / `eval` / `new Function` / `.src=` / `href=` sinks. Text goes through `el(..., text)` / `textContent`, and `setAttribute` is used only for aria, role and data attributes. There are no tokens or keys. Tests `test_11_no_innerhtml...` and `test_n4_no_innerhtml` enforce this.

## Findings

- **NIT** `src/backoffice/onboarding/web.py:564`: `submit_status` maps decisions with `{"pending","approved","rejected","edited"}` and treats anything else as `"pending"`. P3 added the decision `superseded`, and a `superseded` row would show "pending" forever and skip `_clear_decided` on the GET. No code supersedes a `config_draft` with that value today, so this is latent. Fix: add `"superseded": "superseded"` to the map.
- **NIT** `src/backoffice/onboarding/web.py:539` (pre-existing, not in this diff): other pending config drafts are closed with plain `decide_approval(other.id, "edited", now)`. If the owner approves the older draft in the gap between `list_approvals` and this write, the applied draft's row is overwritten to `edited`. Config stays correct because the executor's CAS claim already ran, but the audit and UI then read "superseded". Fix: use `tools.store.decide_approval_if_pending(other.id, "edited", now)`.
- **NIT** `src/backoffice/onboarding/web.py:~375`: `contact.email` now comes from kv `google_account` at submit time. That address is set by Google sign-in, not typed by the owner. It is still shown on the draft card ("Contact: email ...") and applied only on Approve, so rule 14 holds. Make sure the card line is not truncated by `_short`, so the owner can see a changed address before approving. No code change is needed if `_short` keeps addresses intact.
