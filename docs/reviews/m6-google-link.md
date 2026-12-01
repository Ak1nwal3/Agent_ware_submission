# Review: m6-google-link + website pause/resume Telegram notice

Scope: plan `docs/plans/m6-google-link.md` (criteria 1-66), the "Add-on plan" (web pause/resume notice), the `/signup` guard fix.
Files read: `tools/{google_auth,gmail,pause_guard,factory}.py`, `app.py` (google, pause, decide, build_toolbox), `monitor/{views,google_link}.py`, `monitor/web/app/{app.js,integrations.html,dashboard.html}`, `onboarding/profile.html`, `store/sqlite.py`, `scheduler/{poll,jobs}.py`, `core/{blocked,act,records,approvals,pipeline,proactive,owner_intent,owner_mail,owner_commands,owner_text,decide,scheduling}.py`, `contracts/{tools,db}.py`.

Result: **2 BLOCKING, 12 NIT.**

What holds up (checked, no finding):
- Token handling. The token is read only in `_revoke_and_delete`. It goes only in the form body to `https://oauth2.googleapis.com/revoke` (timeout 10). It is never logged (status code only), never audited, never returned, and never in exception text (every except logs `type(exc).__name__` only). The token file is deleted whatever Google answers, with a `{}` overwrite as fallback and 500 `token_not_removed` if both fail.
- Change-account deletes the token before the new consent. A cancelled or partial consent leaves no token, so the state is `disconnected`. A partial reconnect raises `ValueError("partial")` before anything is written, so the old token stays. There is no half-linked state.
- Every new POST (`/api/google/disconnect`, `/api/google/change-account`, `/api/app/integrations/{service}/switch`, `/api/google/notice/dismiss`) uses `require_api_local_session`: session or Bearer, cross-site 403, local-only, JSON, 64 KB cap. `/auth/google/connect` with `{"reconnect": true}` keeps `require_local_session`. Pause routes stay session + same-origin.
- `pause_guard`. Every Protocol method of all four wrappers checks `_svc()`, reads included. Writes check pause first. Gmail `send`/`create_draft` check `check_send` only after `_svc()`. Nothing outside `tools/` builds a real client or reaches `._i`, except the read noted in N4. Swaps happen in place on the same guard objects that the scheduler shares.
- Proactive holds return `paused` without `mark_sent` or `mark_blocked`, and send no owner alert. `run_due` skips the three customer-mail jobs while Gmail is off or `poll_skip` is set.
- Telegram callback buttons go through `map_callback`, which turns them into the same `<id> <choice>` text handled by `owner_commands.apply`. There is no separate executor.
- Pause notice. The flag is set before the notice. `_notify_owner_pause` never raises and returns `none` when the state did not change. Telegram-side pause is untouched, so there is no echo. Each notice writes one `web_pause_notice` audit row, and the body has no secrets.
- XSS. `app.js` has no `innerHTML`, `insertAdjacentHTML` or `outerHTML` anywhere. The address, warnings, stale text and toasts all go through `textContent` (`el()`, `setText`, `toast`).
- `/signup`. `require_signup_page_session` and `require_local_session` use `challenge=False`, so no Basic prompt appears.

---

## BLOCKING

### B1. A stale owner task sends from the new account through Telegram/WhatsApp
- **Where:** `src/backoffice/core/owner_commands.py:260-277`, `src/backoffice/core/owner_mail.py:107`. Owner: core-builder.
- **What's wrong:** `google_link._cleanup` (google_link.py:129-131) puts every pending non-draft approval into `google_stale_approvals`, owner tasks included (plan criterion 36). The stale check lives only in `approvals.execute_approval`. The `owner_task` branch of `apply()` calls `owner_mail.execute(ap, tools)` directly, and `owner_mail.execute` never reads the stale list. The web route refuses (app.py:1021), but Telegram/WhatsApp does not.
- **Failure scenario:** Under account A the owner says "email all my clients about the new price" and gets task #12 to confirm. The owner changes the account to B. Then the owner taps Approve on #12 in Telegram, or sends "12 1". Every recipient gets the email from B.
  - The Approvals page says this approval "cannot be sent from the new account", and the change confirm text promises the same, so the web and Telegram paths disagree.
  - This is the only stale kind that really goes out. Stale `action` approvals carry an old `thread_id`, and `_mime`'s `threads().get` returns 404 in the new mailbox. Owner tasks have no thread.
  - This breaks focus (4) and criterion 37.
- **Fix:** At the top of `owner_mail.execute`, add `if approvals.is_stale(ap, tools): return ActResult(outcome="failed", detail=OWNER_TASK_STALE)` before any send. Text: "This was planned under your previous Google account, so nothing was sent. Reject it, or ask again." In `owner_commands` (owner_task branch, choice 1), reply with `OT.stale_refused(aid, r.detail)` when `r.detail` is that text. Use a separate wording: `STALE_TEXT` ("This email came to ...") is wrong for an owner task. Test: put task id in `google_stale_approvals`, send `"<id> 1"` through `handle_owner_message`, assert no `gmail.send` call and the approval is still pending.

### B2. After Disconnect (or a cancelled Change account), a restart blocks forever on a browser consent before the website starts
- **Where:** `src/backoffice/tools/factory.py:239-242` (`build_tools` calls `make_gmail()` / `make_calendar()` unconditionally) and `src/backoffice/app.py:1239` (`build_toolbox`), reached from `main()` (app.py:1276) before uvicorn starts. `get_toolbox()` (app.py:37-41) does the same lazily inside a web request. Owner: integrations-builder (`factory.py`), with a one-line change in `app.py` for runtime-builder if needed.
- **What's wrong:** With no token, `GmailClient()` calls `get_credentials(BASE_SCOPES)`, which falls through to `flow.run_local_server(port=0)` with no timeout. That path existed before this change. Disconnect and the cancelled-change path now make "no token at startup" a normal, UI-driven state. The plan's own invariant (Verified facts: "NO real client may be constructed without a valid saved token") is not applied to startup.
- **Failure scenario:**
  - The owner presses Disconnect Google, which says "stops ... until you connect again". Later the owner restarts the agent, as the `restart_needed` banner tells them to.
  - `main()` blocks on a browser consent, uvicorn never starts, and the website, monitor and Telegram webhook are unreachable.
  - If `GOOGLE_CREDENTIALS_FILE` is missing, startup crashes instead.
  - On a headless or ngrok demo box it hangs with nothing on screen.
- **Fix:** In `build_tools`, when the token lacks `BASE_SCOPES` (use `google_auth._saved_scopes(...)`, not `is_connected()`, so an older Gmail+Calendar-only token still works), build `GuardedMail(OfflineClient(), ...)` and `GuardedCalendar(OfflineClient(), ...)`. `rebuild_google` already swaps real clients in after a connect through the hook. As an alternative, wrap construction in `google_auth.no_consent()` and fall back to `OfflineClient` on `ConsentNeeded`. Test: unset or remove the token, call `build_toolbox()` with a fake `InstalledAppFlow` that fails if called, and assert the guards raise `not_connected`.

---

## NIT

### N1. Account switch: clients are swapped in before the mailbox-bound cleanup runs
- **Where:** `src/backoffice/monitor/google_link.py:164-176`, `src/backoffice/tools/factory.py:294-307`. Owner: runtime-builder.
- **What's wrong:** `rebuild_google` swaps the new clients in, then makes a network `getProfile` call, and only then does `_cleanup` stop threads and mark stale approvals. For a few hundred ms the guards are live on account B while old approvals are not yet stale and old threads are still `open`.
- **Failure scenario:** A Telegram Approve, or a scheduler tick (poll clears `poll_skip`, then `reply_chasing`), lands in that window. It is NIT because thread-bound sends fail with 404 in the new mailbox, and owner tasks are covered by B1.
- **Fix:** For `kind == "change"` (the guards are already offline), run the threads and approvals steps before calling `rebuild_google`. In general, read the address from the freshly built Gmail client before `swap_inner`.

### N2. Change-account starts the consent before the guards go offline (plan criterion 16 order)
- **Where:** `src/backoffice/tools/google_auth.py:288-294`, `src/backoffice/app.py:910-919`. Owner: integrations-builder / runtime-builder.
- **What's wrong:** The plan's order is revoke, delete, offline, consent. The code is revoke, delete, consent thread start, then (in the route) `rebuild_google` takes the guards offline. If revoke failed, the old in-memory access token still works until the route's rebuild.
- **Fix:** Call `factory.rebuild_google(tools)` (or `_offline`) in the route right after the token is gone and before the thread starts. A simple way is to give `change_account_in_background` a `before_consent` callback.

### N3. Calendar off: a day-only or out-of-hours booking still gets a customer email with unchecked times
- **Where:** `src/backoffice/core/decide.py:168-170`, `src/backoffice/core/scheduling.py:75-82` (`render_time_question` swallows the `ActionBlocked`). Owner: core-builder.
- **What's wrong:** Criterion 56 and the copy ("booking requests are sent to you to decide") say there is no customer email while Calendar is off. For "Can I come Friday?", `decide` calls `render_time_question`, which catches the `service_off:calendar` block and falls back to opening-hours times. The pipeline then emails a clarify with times that were never checked. Nothing is booked, so this is not unsafe.
- **Fix:** In `render_time_question` (and `render_offer_question`), re-raise when `isinstance(e, ActionBlocked) and calendar_hold(e.reason)`. Move the `decide()` call (pipeline.py:79) inside the hold-aware `try`, or catch it there the same way.

### N4. The address read ignores the Gmail switch
- **Where:** `src/backoffice/tools/factory.py:305-307`, `src/backoffice/monitor/google_link.py:199`. Owner: integrations-builder / runtime-builder.
- **What's wrong:** `account_address()` is called on the raw client (or `_i`), so `getProfile` reaches Gmail even when `svc_off:gmail == "1"`. It is read-only and harmless, but the plan says "off" blocks every call.
- **Fix:** Add `GuardedMail.account_address()` that calls `_svc()`, and use the guard in both places. Treat `ActionBlocked` as "".

### N5. Held booking text is wrong for cancel and quote, and a held reschedule loses its booking id
- **Where:** `src/backoffice/core/pipeline.py:135-142, 194-199`. Owner: core-builder.
- **What's wrong:** `_held_decision` always says "I cannot check free times". A held `cancel` approved later only does "Marked handled. Nothing was sent." (approvals.py:99-100), so the customer's cancel is not carried out. `extra` is reset to None, so a held `reschedule` approval has no `booking_id`.
- **Fix:**
  - Keep `extra={"booking_id": th0.offered_booking_id}` when known.
  - Change the owner text for cancel to "Google Calendar is switched off, so I could not cancel it. Cancel it yourself or switch Calendar on and ask the customer to resend."

### N6. Web pause toast says "Telegram" on WhatsApp installs, and a failed notice is silent
- **Where:** `src/backoffice/monitor/web/app/app.js:240-241`. Owner: runtime-builder.
- **What's wrong:** The toast claims "Telegram was told." even when the owner channel is Twilio. When `owner_notice == "failed"` nothing is shown, so the owner thinks the phone was told. This is a small copy claim (focus 8).
- **Fix:** Use `S.summary.owner_channel` for the channel name. On `failed`, show "Paused. The message to your phone did not go out."

### N7. Concurrent pause requests can send two notices
- **Where:** `src/backoffice/app.py:294-295, 772-773`. Owner: runtime-builder.
- **What's wrong:** `is_paused()` then `set_paused()` is not atomic, so two quick clicks (web plus old `/pause`) can both see `changed=True`.
- **Fix:** Wrap both calls in a module `threading.Lock`. Optional under the deadline.

### N8. New kv key `jobs_held` is missing from the reserved-key list
- **Where:** `src/backoffice/scheduler/jobs.py:247-253`, `src/backoffice/contracts/db.py` comment. Owner: architect (comment) / runtime-builder.
- **What's wrong:** The plan said to dedupe through `poll_skip`. The code adds a new key `jobs_held` that is not in the reserved list.
- **Fix:** Add `jobs_held` to the reserved-key comment in `contracts/db.py`.

### N9. Reconnect where the owner picks a different account leaves the old account's grant live at Google
- **Where:** `src/backoffice/tools/google_auth.py:220-228`. Owner: integrations-builder.
- **What's wrong:** On Reconnect A to B the token file is overwritten, but A is never revoked. The cleanup treats it as a change (good), but access stays granted on Google's side for A.
- **Fix:** Add a note in the change notice for `kind=="reconnect"` changes: "Your previous account may still list this app at myaccount.google.com/permissions." Revoking A after B succeeds is also possible but optional.

### N10. A change with an unreadable address runs cleanup twice
- **Where:** `src/backoffice/monitor/google_link.py:64-68, 170-171`. Owner: runtime-builder.
- **What's wrong:** Change A to "" (address unreadable) runs cleanup but keeps `google_account_last = A`. The next Reconnect that reads B counts as A to B again. A second cleanup marks approvals created under B as stale and stops B's threads.
- **Fix:** After a `change` with `new == ""`, set `google_account_last` to a sentinel such as `"?"` and treat `old == "?"` as "no change" on the next read. Or keep a `google_account_pending_change` flag.

### N11. Integrations shows "connected" when a rebuild left a guard offline
- **Where:** `src/backoffice/monitor/views.py:470-480`. Owner: runtime-builder.
- **What's wrong:** State comes from the token scopes and the audit log only. After a failed rebuild that service is `OfflineClient`, but its badge says Connected. The `restart_needed` banner does cover this.
- **Fix:** When `restart_needed == "1"`, map `connected` to `needs_attention`.

### N12. Out of scope, noted: `load_dotenv(dotenv_path='.env')`
- **Where:** `src/backoffice/tools/google_auth.py:13`.
- **What's wrong:** This line was already there before this change (it loads into env vars and does not read secrets in code). It is not a finding for this diff, and is logged only for the docs/safety pass.

---

## Known leftovers (lead listed; my view)
- **Rollback exemption kept for events created without a customer email until the next send:** accepted. `_booking_confirmed` prunes on any send, and `swap_inner` clears it on rebuild. The worst case is that one owner-tool cancel bypasses pause or the switch for an event this process just created.
- **Stale reject returns `failed` but records `rejected`:** acceptable. `owner_commands.py:291-293` and the web route (`after.decision != "pending"` gives "Rejected.") both read the stored decision, so neither tells the owner it failed.
- **Race between consent and change-account cache reset:** the route writes `google_account=""` after `change_account_in_background` returns. A consent that finishes first (not realistic, it needs user clicks) would have its address blanked until the next sign-in. This is the same root cause as N2, and the fix for N2 covers it.
- **Customer not told after a rejection while paused:** out of scope, agreed.

---

## Round 2 (narrow: round 1 fixes only)

Read only, tests not run. Files read: `core/{owner_mail,owner_commands,approvals,blocked,decide,scheduling,pipeline,records}.py`, `tools/{factory,google_auth,pause_guard}.py`, `app.py` (change route, decide route, build_toolbox, main), `monitor/views.py` (stale text), `scheduler/poll.py`, `monitor/web/app/app.js` (togglePause), `contracts/llm_steps.py`, `tests/test_m6_round1_fixes.py`.

Result: **0 BLOCKING.** B1 and B2 are FIXED. N2, N3, N5, N6 and the web stale wording are FIXED (N5 only partly, see R2-N2). 4 new NITs.

### B1: FIXED
- `owner_mail.execute` (owner_mail.py:110-113) checks `is_stale` before any tool call. It writes an audit row and returns `failed` with `OWNER_TASK_STALE_TEXT`. The approval stays pending.
- `owner_mail.execute` has exactly one caller, `owner_commands.apply` (owner_commands.py:268). Every approve path ends there:
  - explicit `"<id> 1"`
  - `yes` / `continue` (`_YES` leads to `decide(target, "1")`)
  - the `task_reply` router
  - Telegram buttons (`map_callback` gives the same text)
  - the web route (`handle_owner_message` with `"<id> 1"`)
- The web route also refuses first, at app.py:1022-1025, and uses the owner-task wording.
- `owner_commands.py:275-276` replies `stale_refused` ("Send *id 3* to reject it").
- Reject (choice 3, owner_commands.py:263-266) does not call `execute`, so it still works.
- `show_preview` only builds and shows text. It never sends.
- The scheduler and proactive code never touch `owner_task`.
- The "rest" task created after a partial send is a new id, so it is correctly not stale, unless a later change marks it.

### B2: FIXED
- `build_tools` (factory.py:46-63) builds `OfflineClient` when the token lacks `BASE_SCOPES` (an older two-scope token still works). Otherwise it builds inside `no_consent()` and falls back to `OfflineClient` on any exception.
- Every real client constructor calls `get_credentials` at construction time (gmail.py:29, calendar.py:25, docs.py:14, sheets.py:55). The thread-local guard therefore covers them, and later token refreshes never reach `InstalledAppFlow`.
- `build_docs` and `build_sheets` run inside `no_consent()`. Their app.py callers (1199-1223) pre-check the scopes and catch every exception, falling back to None / NullSheets.
- A missing `GOOGLE_CREDENTIALS_FILE` is only read on the consent path, which is now unreachable at startup.
- `main()` and `get_toolbox()` both go through `build_toolbox`. No scheduler thread builds clients.

### N2: FIXED (one leftover race, R2-N3)
`change_account_in_background` (google_auth.py:296-302) revokes and deletes, then calls `_go_offline()` (that is, `mark_all_offline`) under `_lock`, and only then starts the consent thread. The test at tests/test_m6_round1_fixes.py:227 asserts this order.

### N3: FIXED
- `render_time_question` and `render_offer_question` (scheduling.py:83-85, 110-112) re-raise calendar holds.
- `decide.py:171-178` turns that into `ask_owner/confirm_booking`.
- In the pipeline, `choose_slot`, `render_offer_question` and `R.handle` now run inside the hold-aware `try` (pipeline.py:107-143), and `act_booking` is covered at 161-167.
- `approvals.py:131` also reaches `render_offer_question`. `execute_approval` catches that as "Switch it on, then approve again". That is correct.
- Non-calendar `ActionBlocked` is re-raised, the same as before.

### N5: FIXED for the text, PARTLY for the booking id (R2-N2)
The `_held_decision` keys (`cancel_booking`, `send_quote`, `log_document`, `answer_question`, `label_spam`, `reschedule`, `confirm_booking`) all match real `ActionKind` values in contracts/llm_steps.py:14-18. `proposed0` is captured after the reschedule promotion (pipeline.py:87-89), so it is right.

### N6: FIXED
`togglePause` (app.js:240-247) uses `res.data.owner_channel` (`_channel_label()`, app.py:353) and shows a toast when the notice failed.

### Web decision route, owner_task stale wording: FIXED
`app.py:1025` and `views.py:365-366` choose `OWNER_TASK_STALE_TEXT` for `owner_task`.

### New findings

#### R2-N1 (NIT, NEW). A startup build failure with a valid token is silent and looks "connected"
- **Where:** `src/backoffice/tools/factory.py:50-55`. Owner: integrations-builder.
- **What's wrong:** With a full token whose construction fails (a revoked refresh token leads to `RefreshError` or `ConsentNeeded`, or the network is down at boot), Gmail and Calendar quietly become `OfflineClient`.
  - `google_restart_needed` is not set, so Integrations shows Connected (same root as N11).
  - Poll writes a single `poll_skipped:not_connected` row whose reason says "polling resumes on its own". It does not resume until the owner reconnects or restarts.
  - The owner is not alerted (rule 11). Nothing unsafe is sent.
- **Fix:** In `_make_or_offline`, when `_base_connected()` is true but `make()` raises, call `store.kv_set("google_restart_needed", "1")`. `build_tools` has `store`, so pass it in. Optionally also `logging.error` it. Integrations then shows the existing restart/reconnect banner.

#### R2-N2 (NIT, N5 leftover). A held reschedule keeps its booking id only when the thread had an offer
- **Where:** `src/backoffice/core/pipeline.py:139`. Owner: core-builder.
- **What's wrong:** The booking id comes from `th0.offered_booking_id` only. A first "move my booking to Friday" email (records `_reschedule`, where `_own_booking` found `b.id`) hits the calendar hold in `render_time_question` or `choose_slot`. The id is lost, so the approval has no `booking_id`. The test (test_m6_round1_fixes.py:265) only covers the thread-with-offer case.
- **Fix:** Carry the id on the exception path. For example, in `records._reschedule`, wrap the calendar calls after `_own_booking` with `except ActionBlocked as e: e.booking_id = b.id; raise`, and in the pipeline use `getattr(b, "booking_id", None) or th0.offered_booking_id`. Or let the owner text say "find the booking yourself". Low priority.

#### R2-N3 (NIT, round 1 leftover narrowed). The change route still blanks `google_account` after the consent thread has started
- **Where:** `src/backoffice/app.py:920-921`. Owner: runtime-builder.
- **What's wrong:** The guards are now offline before consent, so nothing can send from the old account. But `rebuild_google(tools)` and `kv_set("google_account", "")` still run after `_start_thread_locked`. A consent that finishes first is only theoretical, since it needs user clicks. In that case its hook writes `google_account=B`, and the route then blanks it until the next read. `rebuild_google` itself is harmless: it is serialized by `_rebuild_lock` and re-checks `is_connected()`. Display only.
- **Fix:** Move `tools.store.kv_set("google_account", "")` to before `google_auth.change_account_in_background()`. Drop the now-redundant `rebuild_google` call, or keep it.

#### R2-N4 (NIT, NEW). `mark_all_offline` is process-wide
- **Where:** `src/backoffice/tools/pause_guard.py:33-41, 49-52`. Owner: integrations-builder.
- **What's wrong:**
  - Every `_Paused` instance registers in a module `WeakSet`. There is no leak, because instances drop when they are collected.
  - It marks offline every live guard in the process, whatever its store. In production there is one Toolbox, so the result is correct.
  - In the test suite, a change-account test also takes offline any guards from other tests that are still referenced (for example module-level fixtures). That could cause order-dependent failures.
  - The discarded `GuardedSheets(NullSheets)` from `build_tools` is also hit if it is still alive. It is harmless.
- **Fix:** None needed for the deadline. To tidy it, have `change_account_in_background` accept a `before_consent` callback, and let app.py pass `lambda: factory._offline(tools)`. Keep the registry as a fallback.

### Summary
Blocking: 0. Not fixed: none. Partly fixed: N5 booking id (R2-N2, NIT). New NITs: R2-N1, R2-N3, R2-N4.
