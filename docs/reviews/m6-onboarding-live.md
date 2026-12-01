# Review: m6-onboarding-live

Plan: `docs/plans/m6-onboarding-live.md`. Scope: the files the lead listed (app.py api, guards, webhook /start branch and bind; config_loader; telegram_link; telegram.py `call`/`set_owner_id`; onboarding web/apply/draft; contracts SETUP_FIELDS; onboarding pages and styles; the four test files).
Test run: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q -p no:cacheprovider` gives **1390 passed** (the baseline was 1225).

Result: **2 BLOCKING, 9 NIT.**

## What holds (checked, no finding)
- Rule 15: `telegram_webhook` checks the secret before it reads the body (app.py:613-616). Test 04 covers it.
- Stranger isolation: a non-owner can only reach `parse_start`, then `record_start`. `record_start` never overwrites a candidate, because only the `waiting` state accepts a Start. Binding needs `POST /api/telegram/link/confirm` from a signed-in, local session. Groups, bots, forwards, callbacks and texts over 100 characters are ignored. The stranger gets no media download, no `parse_inbound` call and no `last_owner_message_at` update. The failure reply is the same text for every failure case. Both hash comparisons always run. The token and the code are stored only as sha256 hashes. Expiry uses the wall clock. Locking after 10 wrong guesses works. One module lock covers every read-modify-write.
- Local-only guard on `/api/telegram/*`. CSRF covers PUT and POST. Requests must be JSON (415 otherwise), bodies over 64 KB get 413, and every `/api` response has `Cache-Control: no-store`.
- Rule 14: no new route calls `save_config` or `approve`. `changes_from_sections` filters on `SETUP_FIELDS` and skips `PROTECTED_PATHS`. `apply_draft` filters again. Submit inserts the approval before it supersedes other drafts. A double submit sends nothing.
- Owner id is kept on both config objects. Confirm sets the id on `tools.config` and on the channel's own `_cfg`. `current_config()` takes `trust` from the live `tools.config`, so approve and undo keep the bound id (test 34b). An env owner id wins over the stored one (loader and app use the same predicate).
- XSS: the pages write server text only with `textContent` or `el()`. The `t.me` link is checked with `new URL` and must be `https:` on `t.me`. The pages have no `innerHTML`.
- Pause: the stranger reply is skipped while paused. Greeting and test message are owner-channel messages, as the plan says.
- Bot token: test 23 uses a sentinel and checks responses, audit rows and logs. `call()` raises only token-free errors. No `.env` reads in scope (the CLI `load_dotenv` existed before this task).

## BLOCKING

### B1. The link token reaches the audit log and the LLM when the already-bound owner presses Start
**Where:** `src/backoffice/app.py:623-626`, together with `src/backoffice/core/owner_commands.py:101`.
**Problem:** The owner branch runs before any link handling. A bound owner who opens a new link on their own phone sends `/start <token>` (or the code). That message goes to `_handle_owner`, then to `handle_owner_message`. There, `InboundItem.subject=text[:120]` puts the live token into an audit row, and the text then goes to the OpenAI classify step.
This breaks rule 13 and plan criterion 2 ("no audit row contains the token"). The audit log is readable through the tunnel on `/monitor` and `/audit`. Binding still needs the local Yes, so the harm is limited, but it is still a credential leak. It also leaves the web page stuck on "Listening for your Start" until the link expires, because the Start is never recorded.
The demo path hits this: a bound owner clicks "Make a new link", then presses Start in their own chat.
**Fix (runtime-builder):** In the owner branch, before `_handle_owner`, call `telegram_link.parse_start(upd)`. If the result is not `None`, do not run the pipeline. Write one audit row `telegram_link_start_from_owner` with result `telegram_id=<id>` and no text. Then call `LinkStore.cancel()`, or leave the link alone. Reply to the owner with a fixed `send_to_owner("This Telegram account is already connected.")`. Return. Add a test: bound owner sends `/start <token>`. Expect no audit row that holds the token, no `_handle_owner` call, and the link not in `confirm`.

### B2. The web draft summary hides the new signature and contact values, so the owner approves without seeing them (rule 14: "readable draft")
**Where:** `src/backoffice/onboarding/draft.py:74-77`.
**Problem:** `describe()` shows only "Contact details updated" and "Signature updated". The signature goes into every customer email. The contact email and phone are shown to customers. Any session holder can stage and submit these values, including a tunnel visitor with `MONITOR_TOKEN`, because `/api/onboarding/*` is not local-only. The owner's Approve then makes text they never saw live: for example payment details or a phishing link in the signature.
AGENTS.md rule 14 says the owner confirms a *readable* draft. The plan chose these short lines, but they defeat the point of the approval step. Lead: this departs from the plan text, so please confirm.
**Fix (core-builder):** Show the values in the summary:
- `Signature: "<_short(value, 60)>"`
- `Contact: email <_short(email,40)>, phone <_short(phone,20)>, address <_short(address,40)>`, with an empty value shown as "none"

`format_html` already escapes the text. Also add aliases to the services line (`also: a, b`), because an alias changes which service, and so which price, matches a customer email. Update test 38 and test 30 to assert the values appear (cut to 60 characters).

## NIT

1. **`src/backoffice/channels/telegram_link.py:293` (`commit_bind`)** (integrations-builder). The method does not check again, under the lock, that the state is still `confirm` and that the stored candidate is the same `telegram_id`. Between `confirm_candidate` and `commit_bind`, the greeting call can take up to 20 s. In that time the owner's own "No" or "Make a new link" from another tab gets overwritten: the old candidate is bound and the new link is marked `connected`. Expiry during the greeting is also ignored. A stranger cannot use this, because the candidate cannot change. **Fix:** inside the lock, raise `LinkError("nothing_to_confirm")` unless `state=="confirm"` and `candidate.telegram_id == cand.telegram_id` and the link has not expired. The route then returns 409.
2. **`src/backoffice/app.py:443` and `:478`** (runtime-builder). `api_telegram_confirm` is `async def`, but it calls blocking `greet()` (httpx, timeout 20 s) and `deliver_queue()` (one send per queued message, with retries) on the event loop. While these run, the whole app stops, including webhooks and `/pause`. **Fix:** make the handler a sync `def` that reads the body through a small dependency, or wrap the calls in `await run_in_threadpool(...)`. Run `deliver_queue` as a `BackgroundTasks` task.
3. **Telegram confirm Yes carries no identity** (runtime-builder, integrations-builder). The page cannot prove that the account it showed is the one being bound. With NIT 1 in place, this matters only for the owner's own tabs. **Optional fix:** status returns a random `candidate_ref` (stored in the record), confirm sends it back, and the server compares it.
4. **`src/backoffice/app.py:398` (`_link_view`)** (runtime-builder). A Telegram owner id set in the yaml `trust.owner_telegram_id` (not env, not kv) shows as `none`/"Connect Telegram", even though submit and the test message work. **Fix:** treat a live `tools.config.trust.owner_telegram_id` as rule 2 ("managed outside the web") when there is no `tg_owner`.
5. **`src/backoffice/app.py:636` (`_reply_allowed`)** (runtime-builder). The reply throttle is one global budget, so a stranger can flood it and the real owner then gets no "Almost done" reply. The page still shows the candidate, so nothing breaks. **Accept, or** give each `chat_id` its own budget inside the global one.
6. **Audit gaps** (runtime-builder). Confirm returning 409/410 and link returning 409 (`not_enabled`, `owner_set_in_env`) write no audit row. Confirm after expiry changes the state to `expired` with no audit row. **Fix:** add `_audit_web(..., "telegram_link_confirm_rejected", result=<code>)`.
7. **Copy truth, `src/backoffice/monitor/web/onboarding/telegram.html:59`** (runtime-builder). "If you skip, requests wait on the Approvals page until you connect Telegram." The `/app/approvals` page is a static sample, and the onboarding submit returns 409 with no Telegram connected, so nothing waits. Only the monitor's pending table and the owner queue exist. **Fix:** "If you skip, the agent keeps your requests in a queue on the monitor page and sends them when you connect Telegram. Sending your setup for approval needs Telegram."
8. **Copy truth, Telegram needs a public webhook** (`telegram.html:67`, `waiting` view) (runtime-builder). Nothing on the page says that the Start step only arrives when Telegram can reach this computer (tunnel plus `set-webhook`). Without that, the page waits until the link expires. **Fix:** add a small line in the waiting view: "Nothing happening? Telegram must reach this computer. See the README (tunnel and set-webhook)."
9. **Copy truth, `review.html:64`** (runtime-builder). The footer always says "Draft saved", even when nothing is staged, and `onboarding.js` never updates it on Review. Also, `onboarding.js:213` drops a blanked service row, so the review list looks like the service was removed, but it stays live (rule 14: no wipe). **Fix:** set `data-saved` from `staged` in `render()` ("Draft saved" / "Nothing saved yet"). On the services page, show an error for a blanked row that was a stored service ("Services can't be removed here"), or keep the row.

## Test quality
The tests are good. `tests/test_onboarding_live.py` maps one to one onto criteria 1-48, uses sentinels for token, name and secret checks with `caplog`/`capsys`, moves the wall clock for expiry, covers the stale config object after an approve (test 15, test 34b), and checks for byte-identical failure replies.
Gaps (tester):
- No test that a bound owner's `/start <token>` stays out of the audit and the pipeline (B1).
- No test that the summary shows signature and contact values (B2).
- No race test that `commit_bind` refuses after a cancel or a new link (NIT 1).

---

## Round 2

Checked with Read and `git diff` against round 1. Test run: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest -q -p no:cacheprovider` gives **1405 passed** (round 1: 1390).

Result: **1 BLOCKING (B2 not fully fixed), 7 NIT** (3 still open from round 1 and accepted, plus 4 new small ones). **Verdict: not clean.** This was round 2, the last round, so it goes to the lead.

### Fixed and verified
- **B1 (fixed).** `app.py:648-656`: in the owner branch, `parse_start(upd)` runs before `_handle_owner`. A Start with a payload, or a typed `XXX-XXX` code, goes to `_link_start(..., owner=True)` and returns. It never reaches `handle_owner_message`, so no `subject=text[:120]`, no LLM call, and no `last_owner_message_at` update. Audit rows from `_link_start` (`app.py:707-717`) have the subject `(content not logged)` and the result `telegram_id=..., reason=...` only, with no payload. `record_start` moves the link to `confirm`, so the web page leaves "Listening" and the local Yes is still required. The reply respects the pause and the throttle (`app.py:718`) and is sent in the background. Edited messages and callbacks with a token have no `message` key, so they fall to `_stranger` and are audited as `ignored` with no content.
- **B2 (partly fixed, see B2-R2 below).** `draft.py:39-44, 57-59, 75-89`: `describe` now shows business name, signature, contact and service aliases ("also called ..."). `_short` removes control characters, masks secrets with `redact_secrets`, and `format_html` escapes the text. Aliases and business name are fine.
- **NIT 1 (fixed).** `telegram_link.py:293-308`: `commit_bind` checks again under `_LOCK` for state `confirm`, not expired, and the same `telegram_id`. On failure it raises before any `_save`. `_confirm_sync` (`app.py:490-496`) returns 409, writes `telegram_link_confirm_rejected`, and skips `set_owner_id`, the config change and the `telegram_owner_bound` row. The link record is not touched, so a new link stays `waiting`. Tests at lines 1383 and 1412 cover it.
- **NIT 2 (fixed).** `api_telegram_confirm` reads the body async, then `await run_in_threadpool(_confirm_sync, answer)`. `greet`, `commit_bind` and `deliver_queue` run on a worker thread. `api_telegram_link` is a sync `def`, so it runs in the threadpool too. The webhook path does only fast SQLite work on the loop and sends the reply as a background task. Thread safety: `SqliteStore` uses `check_same_thread=False` with an RLock. `_LOCK` is not taken again inside itself (`stored_owner_id` and `_owner_info` do not lock). `_REPLY_LOCK` guards the throttle read-modify-write.
- **NIT 4 (fixed).** `_link_view` treats an owner id set in the yaml as connected (`app.py:420`).
- **NIT 6 (fixed).** `telegram_link_rejected` covers link 409s, `telegram_link_confirm_rejected` covers confirm 409/410 and commit refusals, and `telegram_link_cancelled` covers No. None of these rows holds a token, code or text.
- **NIT 7, 8, 9 (copy, fixed).** The skip line in `telegram.html:59` is now true. The waiting view says the Start needs a tunnel and a webhook (`telegram.html:68`). The Review footer uses `staged` (`onboarding.js:491`).
- **Form wrapper.** No `<form>` is left on any page. `#onb-form` is a `div`. The Enter handler (`onboarding.js:242-248`) bubbles from text and number inputs to `next.click()`, which runs the same PUT-then-navigate path. Textareas (signature) are left alone. All pages use only text, number, checkbox and radio inputs, so Enter-to-save covers every text field. The `submit` listener does nothing now but does no harm. For a11y, the skip link, `role="alert"` errors and `aria-disabled` on Next are unchanged.
- **Rule 14.** No new route calls `save_config` or `approve`. The only `save_config` is the existing seed in `config_loader.py:52`. `_with_stored_owner` only overlays `trust.owner_telegram_id` from kv `tg_owner`, which only `commit_bind` writes after the local Yes. An env owner id still wins.
- **Rule 15.** `telegram_webhook` checks the secret (`app.py:639-640`) before `request.body()`.

### Still open from round 1 (accepted)
- **NIT 3, candidate ref.** Acceptable. With the `commit_bind` re-check, a mismatch can only come from the owner's own tabs.
- **NIT 5, per-chat throttle.** Acceptable. A flood only blocks the "Almost done" reply. The candidate still shows on the page, and pause still works.
- **NIT 9b, blanked service row (`onboarding.js:212`).** Acceptable. The merge never deletes, so the service stays live (rule 14 holds). The only cost is misleading Review text. Fix after the demo: show "Services can't be removed here" for a blanked row that was a stored service.
- **Other.** Round 1 has no fourth open NIT. Every other round 1 item is fixed above.

### BLOCKING

#### B2-R2. The draft summary still hides most of the signature and address, and it hides cleared contact fields (rule 14: "readable draft")
**Where:** `src/backoffice/onboarding/draft.py:39-44` (`_short`, cut to 60) and `:78-82` (contact).
**Problem:**
- `web.py:107` accepts a signature of up to 500 characters, and `web.py:106` an address of up to 200. The Telegram Approve message shows only the first 60, then "…". So "Warm regards, Zed Studio. Thank you for choosing us!…" followed by 440 hidden characters of payment details is still approved unseen.
- In B2's threat model, the person who sees the web Review page is the tunnel session holder (the attacker). The owner sees only the Telegram message, so "the full value is on Review" does not protect the owner.
- This is a flaw in my round 1 fix text, which said to cut to 60. The fix is still incomplete.
- Second gap: `if v.get(key)` drops empty contact fields. Clearing the contact email, so that customers lose the reply address, shows up only as "Contact: phone X". Round 1 asked for "none" here, and that was not done. When all three fields are empty, the line falls back to a raw dict repr.

**Fix (core-builder):**
- In `describe`, don't cut `signature`, `contact.*` or `business_name`. Use the field's own maximum (500/200/40/…), or no cap for these paths. Keep the control-character cleanup, `redact_secrets` and the escaping.
- `split_message` already splits long Telegram messages.
- Contact: always list all three fields, and show an empty value as `none` (`email none; phone +234...; address none`). Never fall back to `_short(change.value)`.
- Update `test_b2_describe_shows_contact_signature_name_aliases_cut_masked`:
  - assert that the last 20 characters of a 500-character signature appear in the output;
  - assert that `email none` appears when the email is cleared.

### New NIT
1. **`telegram_link.py:297`**: `commit_bind` raises `nothing_to_confirm` when the link has expired, so the `410 expired` branch at `app.py:494-495` never runs, and the expired state is only saved on the next `status()` call. **Fix:** raise `LinkError("expired")` and save the expired state first (call `_expire_if_due(rec)`) before the state check.
2. **`app.py:485-496`, greeting then refused bind**: if `commit_bind` refuses after the greeting went out (the owner cancelled or made a new link in another tab), the Telegram chat has already been told "Connected. This chat now controls..." but nothing was bound. The web page gets 409 and an audit row is written, so this is not silent, and only the owner's own tabs can cause it. Related: `fail_delivery` (`telegram_link.py:316`) and the No path (`app.py:472-475`, `status()` then `cancel()` outside one lock) overwrite the link record without checking it is still the same link, so a link made in another tab during that window gets marked `blocked`/`used`. **Fix (optional):** on a refused commit, send a fixed "Not connected. Make a new link on the web page." to `cand.chat_id`. Make `fail_delivery` and `cancel` take the expected state, `confirm`, plus the candidate id, and do nothing if those don't match.
3. **Owner-branch parse is exact-match (`telegram_link.py:103-112`).** A bound owner who types the code inside a sentence ("code is ABC-DEF"), or without the dash, falls through to the pipeline. The text then reaches the audit subject and the LLM. **Why NIT and not BLOCKING (lead can overrule):** the main path is safe. A deep-link tap always sends an exact `/start <token>`, and Telegram trims whitespace. A leaked code also lasts only 10 minutes and still needs the local Yes. This case is much less likely than the B1 path. **Fix:** in the owner branch, also run `_START_RX.search` / `_CODE_RX.search` (case-insensitive, dash optional) on the text. Send any hit to the link flow, not the pipeline.
4. **Copy (`telegram.html:68`)** points to "the README", but `README.md` does not exist yet. **docs-writer:** add the tunnel and `set-webhook` steps to README at M6.
