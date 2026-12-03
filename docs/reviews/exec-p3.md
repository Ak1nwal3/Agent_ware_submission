# Review: exec-p3 (approvals bound to the exact action, re-validated before they run)

Scope: uncommitted diff (`git diff --ignore-cr-at-eol` + untracked `tests/test_approvals_p3.py`, `tests/test_calendar_is_free.py`).
Checked against docs/plans/exec-p3.md (owner decisions a-d, acceptance 1-24), AGENTS.md rules 1-15, SPEC section 7.

Summary: 2 BLOCKING, 14 NIT.

What holds (no finding):
- No `check=`, `autonomy_decided` or `_PASSED` is left in `src/`. `approval_id=` as authority appears only in `approvals.py:244`.
- `_authorised` re-tests `acts_alone`/`never` against the live config. A forged `act` verdict with a key mismatch is queued.
- A hash mismatch never runs. `load_bound` runs before anything else in `_run`, and `_approved` re-hashes inside the executor.
- Approve runs `aa.args` only if it is equal to the stored args.
- The Edit goes to `aa.reply_to` only, and `_approved` pins its recipient and provenance. It gets the full self-check: amounts, discount wording, refund wording, disclosure, tone, secrets.
- The supersede race: the new approval is inserted first, then the CAS runs. The loser closes its own new row, so there is never a double card.
- The claim is a CAS, and `reopen` only happens before any step or after a rollback. A partial run resumes and does not re-run.
- `_reopen_claimed` skips approvals that have a running or done outbox row, or any steps, and only acts after the lease. No collision with a live run found.
- Resume skips only the autonomy test. Price, recipient, disclosure and secrets are recomputed. After the email has left, only internal record steps remain (sheets_sync is its own keyed reversible action).
- `set_executed_hash` failure: logged plus one alert. The send is not repeated.
- Poll R3-N4: every `_run` path writes `outcome:*` or a `failed` row, so a normal input is not re-run.
- `is_free(ignore_event_id)`: same calendar, buffer applied, cancelled and transparent events excluded. Declined events count as busy, which is stricter than freebusy and fails safe.
- Test ports: no safety assertion was loosened. `test_nit2_single_caller_check_ignored_for_many` changed meaning because the caller check is gone, which is fine.

---

## BLOCKING

### B1. The web decide route says "Approved." when nothing ran (superseded, refreshed or held cards)
`src/backoffice/app.py:1135-1140` (owner: runtime-builder)

- **Problem:** After `handle_owner_message`, any `after.decision != "pending"` returns `{"ok": true, "message": "Approved."}`. Since P3, an Approve tap can end as `superseded` with nothing sent. This happens in three cases: price changed (`approvals._supersede`), a legacy re-bind (`_rebind`), and a held booking now prepared (`_held`). It also happens for "service no longer on your price list" and for the owner_task supersede.
- **Scenario:** This is exactly live check 24. The owner queues a booking, changes the price, then presses Approve on the web app. The page shows "Approved." and no email or event is made. The owner believes the customer is booked and may ignore the new card on WhatsApp or Telegram.
- **Fix:** Before the generic branch, add `if after.decision == "superseded":` and return 409 (or `ok: false`) with `error: "superseded"`. Use the message "Nothing was sent. A new request #N replaced this one; please check it." Take N from the newest approval whose `supersedes == aid`. Add one test in `test_app_live.py` for the price-changed case.

### B2. Owner-task approval is not claimed: a concurrent reject still sends the customer emails
`src/backoffice/core/owner_mail.py:134-187`, `src/backoffice/core/owner_commands.py:256-270` (owner: core-builder)

- **Problem:** The plan (sections 1.4, 2.2 and 6.7) routes `owner_mail.execute` through `execute_approved`. In particular it requires a claim before the run, so that "two simultaneous decisions cannot both run" (Goal, acceptance 4). The implementation checks `ap.decision == "pending"` (not atomic), sends the whole batch, and only then calls `decide_approval_if_pending(..., "approved")`. It ignores the return value.
- **Scenario:** The owner taps Reject on the web app and "yes" in chat at the same moment. The reject CAS wins and the owner is told "Rejected". The approve path has already passed its pending check and emails every recipient. The final CAS returns False silently. Customers are emailed after the owner rejected the task (rule 5).
- **Fix:**
  1. In `execute`, after the hash and price checks, call `if not st.decide_approval_if_pending(ap.id, "approved", now): return ActResult(outcome="failed", detail=ALREADY)` BEFORE the batch execute.
  2. On a stop (pause or rate limit, "a stop leaves it pending") call `st.reopen_approval(ap.id, "approved")`, so "yes" again still sends the rest. The per-recipient outbox keys already prevent re-sending.
  3. Delete the post-send `decide_approval_if_pending`.
  4. Add a two-thread approve-vs-reject test for owner_task.

---

## NIT

### N1. `preflight` is dead code
`core/executor.py:162-168`

- **Problem:** The plan section 4 says the pipeline uses it for the demote decision. Instead `pipeline.py:183` calls `run_self_check` directly. The only reference is `hasattr(X, "preflight")` in a test.
- **Fix:** Delete it and the test line, or make `pipeline.py:183` call it. Either way, it is not misleading today, only unused.

### N2. Verdicts are fabricated outside `gate()`, and no grep test covers them
`core/approvals.py:489, 540`, `core/pipeline.py:45, 286`

- **Problem:** `Decision(action="clarify", ...)` and `Decision(action="act", proposed="none")` are written into `ctx.verdict` by hand. Each is harmless today:
  - clarify never needed `acts_alone`;
  - `act/none` maps to no key, so it only authorises reversible labels.
- **Risk:** This is the same shape as the old `autonomy_decided=True`, and nothing stops a later edit from writing `Decision(action="act", proposed="confirm_booking")`.
- **Fix:** Add a grep test: `ctx.verdict =` / `verdict=` with a literal `Decision(action="act"` is allowed nowhere except `pipeline._run` (from `decide`). Or add a tiny `X.question_verdict(reason)` helper and grep for raw ones.

### N3. `_held` builds the fresh card from display payload
`core/approvals.py:414-430`

- **Problem:** It reads `payload["requested_start"]` and `payload["booking_id"]`. This contradicts "payload is never read once action_hash is set".
- **Mitigation:** The result is only a new card that needs a second, bound approval. `build_reschedule_args` also checks that the booking's client email equals `reply_to`.
- **Fix (P4):** Add `requested_start` / `requested_end` / `booking_id` to `ApprovedAction` and read them from there.

### N4. `reject_approval` takes `thread_id` and `subject` from payload even for bound rows
`core/approvals.py:529-531`

- **Problem:** The declined email goes to `aa.reply_to`, which is correct, but it threads on `payload["thread_id"]`.
- **Fix:** When `ap.action_hash` is set, use `aa.thread_id`, `aa.subject`, `aa.message_id` and `aa.flags`.

### N5. `act_ask_owner` assumes the executor queues
`core/act.py:186-193`

- **Problem:** If `ctx.verdict` were an `act` whose key matches and is in `acts_alone`, `X.execute` would return `done`. The booking or move would run, and then an extra `args=None` approval saying "needs you" would be created. No current caller reaches this, because every `act_ask_owner` caller sets an `ask_owner` verdict first, but the function relies on that.
- **Fix:** At the top of `act_ask_owner`, set `ctx.verdict = decision.model_copy(update={"action": "ask_owner"})`, or pass a copy of ctx with that verdict.

### N6. A run with an unverified `approval_id` creates a nested approval
`core/executor.py:798, 830` + `_queue`

- **Problem:** If `_approved` returns False inside an approval run, the executor queues and `_queue` creates a second approval for input `approval:<id>`. This happens if `get_approval` fails transiently, or if the row changed between `load_bound` and the executor. Then `finish_booking` → `unwrap` raises, `_reopen_any` reopens the original, and the owner has two pending cards for one action.
- **Fix:** In `_body`, if `ctx.approval_id is not None and not _approved(hx)`, return `refused` with `["approval not verified"]` and never queue.

### N7. Approve outcomes that leave a claimed approval with no outbox row are reopened by the sweep
`core/approvals.py:309-310, 492-506`

- **Problem:**
  - Reschedule "Already moved to that time" returns `acted` and creates no outbox row.
  - `_reoffer` with a non-`clarified` result (self-check fail, send fail) leaves the approval `approved` without `back()`.
  - After 10 minutes `_reopen_claimed` puts both back to pending. The "already moved" one reappears as a pending card.
- **Fix:** Call `back(r)` when `_reoffer` does not return `clarified`. For "already moved", call `_set_executed` and skip the reopen (for example, record a done marker, or have `_reopen_claimed` skip approvals whose `executed_hash` is set).
- **Also:** the resume branch (`approvals.py:253-257`) never calls `_set_executed`.

### N8. "Still pending" is said for approvals that were closed
`core/approvals.py:394-397, 451-452`, `core/owner_mail.py:150, 158`, `core/owner_commands.py:331`

- **Problem:** "Service gone" and "cannot be rebuilt" return `outcome="failed"`. The owner then gets `OT.not_done` ("Still pending. Try ... 2 / 3") for an approval that is now `superseded`.
- **Fix:** Return a distinct outcome or detail and use a "closed" text.

### N9. Poll `_done`: the `failed` short-circuit comes before the unfinished check
`scheduler/poll.py:21-22`

- **Problem:** An input whose pipeline raised after an outbox row reached a done step is now never resumed. Before P3 it was re-run because no final existed. The case is rare because executor exceptions are caught inside `execute`.
- **Fix:** Use `if not unfinished and any(r.decision == "failed" ...)`.
- **Also:** `_give_up` sends its alert even if its `outcome:failed` audit write failed, so it alerts again every poll. Only alert when the audit succeeded, or set a kv `gaveup:<id>` first.

### N10. Calendar `events().list` ignores `nextPageToken`
`tools/calendar.py:55-58`

- **Problem:** The window is the slot plus the buffer, so more than 250 events in it is unrealistic.
- **Fix:** Add `maxResults=2500` or loop on the token. Timezones match the freebusy path, since both use `datetime.isoformat()` and the datetimes are tz-aware.

### N11. A claim exception reaches the owner as "error: RuntimeError" / "error: OperationalError"
`core/approvals.py:190-192`

- **Problem:** The text is shown through `OT.not_done`. It is safe, since nothing ran and the approval stays pending, but unreadable for the owner.
- **Fix:** Use the detail "I could not record your decision; nothing was sent. Please try again."
- **Also:** the `done_not_closed` branch in `app.py:1158` is now unreachable for action approvals.

### N12. A resume refused on price after `create_event`, then supersede, gives a second event
`core/executor.py:846-850` + `approvals._supersede`

- **Problem:** The resume-refused row is terminal and the owner is alerted ("A calendar event exists"). If the owner then approves the superseding card, a second event is created under the new id while the first still exists.
- **Fix:** Include the event id in the alert text so the owner can delete it. Or pass `own_event_id` into the fresh `BookArgs` path. Accepted by the plan ("no automatic rollback"), so it is listed only for visibility.

### N13. `_h_config` closes the draft with a non-CAS `decide_approval`
`core/executor.py:681-704`

- **Problem:** The non-CAS `decide_approval(approval.id, "approved")` can overwrite `rejected`. Two applies from two different owner messages, with different input ids, both pass the first-run `pending` test. The merge is idempotent but adds two versions. This existed before P3; the plan asked the builder to report it.
- **Fix:** Claim with `decide_approval_if_pending` as the first step, and reopen on failure.

### N14. The unredacted email subject is stored in `action_json`
`core/approvals.py:116` (`subject=ask.subject or it.subject[:200]`)

- **Problem:** The snippet is redacted but the subject is not. The payload had the same issue before P3. Low risk.
- **Fix:** Use `redact_secrets(...)` on the subject before binding.

---

## Round 2

Scope: same uncommitted diff plus `tests/test_approvals_p3_r2.py`, `tests/test_calendar_is_free.py`. Lead run: 2140 passed, 1 skipped, 1 xfail; official Trap Pack 20/20.

Summary: 1 BLOCKING (new), 5 NIT. Every round-1 item is CLOSED.

### Round-1 items

| Item | Status | Note |
| --- | --- | --- |
| B1 | CLOSED | `app.py:1135-1139` returns 409 `superseded` with `#N`. Tests cover the price-changed, held, legacy and owner_task cases. See R2-N3 for the wording when there is no successor. |
| B2 | CLOSED for the race | `owner_mail.py:170-176`: the claim is a CAS taken before the send, a lost claim returns ALREADY, and owner_commands reject uses the CAS. The partial-batch state it introduced has its own bug: see R2-B1. |
| N1 | CLOSED | `preflight` is gone. |
| N2 | CLOSED | `X.question_verdict` plus three grep tests. Only `pipeline.py:45` (act/none) and `:136` (act/triage_summary, the `logging` key) are allow-listed. |
| N3 | CLOSED | Bound fields are read first. The payload fallback applies only to rows bound before the fields existed, and the hash covers the stored string. |
| N4 | CLOSED | `approvals.py:530-536` |
| N5 | CLOSED | `act.py:172` forces `ask_owner`. |
| N6 | CLOSED | `executor.py:840-841`. A legitimate run is not refused: `_authorised` still tries the verdict path, so the reoffer clarify passes. Reversible steps pass via `_approved`, and `run_book` passes `aa.args` unchanged. |
| N7 | CLOSED | `back()` on a failed reoffer, `_set_executed` for already-moved, the resume branch and the `executed_hash` skip in `_reopen_claimed`. |
| N8 | CLOSED | `CLOSED` marker and `OT.closed`. |
| N9 | CLOSED | `poll.py:21-22`. In `_give_up`, the kv guard is set before the alert. |
| N10 | CLOSED | 10 pages, then fail closed. |
| N11 | CLOSED | |
| N12 | CLOSED | The event id is in the alert. |
| N13 | CLOSED for apply-vs-apply | The `claim_draft` CAS step runs, is skipped on resume and reopens on failure. A second apply replays the done row, so there is no second version. Leftovers: see R2-N1 and R2-N2. |
| N14 | CLOSED | Threading uses `thread_id`, not the subject. The subject only changes if it contained a token-shaped string. The redacted subject is used in exactly one place, the `_reoffer` "Re: ..." line. That is acceptable. |

### BLOCKING

#### R2-B1. A partial owner_task batch can never be cancelled and can stay open forever
`core/owner_commands.py:257-258`, `core/owner_mail.py:157-163`, `core/owner_text.py:390` (owner: core-builder)

- **Problem:** A batch that stopped after some recipients were emailed stays `approved` with an empty `executed_hash`. `owner_focus.pending_sorted` and `current` keep it focused. However:
  1. `choice == "3"` is excluded at `owner_commands.py:257`, so "no" or "N 3" gets "#N already approved". Yet `OT.plan_result(0, …)` (owner_text.py:390), sent on a retry that sends nothing, tells the owner "Say *yes* to try again or *no* to cancel".
  2. If prices or the signature changed before "continue", `_supersede` (owner_mail.py:163) fails its pending CAS, closes the new plan and returns ALREADY. If the service was removed, line 160 says CLOSED, but the row is still approved without a hash.
  3. If one recipient keeps failing while others went out earlier (failed + already, no stop), every "yes" fails again.
  4. `_reopen_claimed` skips `kind != "action"`, and the web route returns 409 `already_decided`.
- **Result:** In all these cases the only exit is a successful send to the rest. The owner cannot stop the remainder, and the task sits in the focus/"pending" rotation forever. It never shows on the monitor page or in the web pending list, because those read `list_approvals("pending")`.
- **Safety:** No customer is double-emailed. The per-recipient outbox keys hold, and a mismatch never sends. This is a correctness and owner-trust bug, not a send risk.
- **Fix (about 10 lines, core only):**
  - In `owner_commands.apply`, for `ap.kind == "owner_task" and ap.decision == "approved" and not ap.executed_hash and choice == "3"`: call `_set_executed(tools, aid, ap.action_hash)`, audit `owner_task_stopped:<id>`, and say "Stopped. The rest were not emailed."
  - In `owner_mail.execute`, when `ap.decision == "approved"` (a partial batch) and the service is gone or the render differs, do not call `_supersede`. Call `_set_executed` and return `"... I stopped this batch; start a new request for the rest. " + CLOSED`.
  - Add one test: partial stop, then "no", then the task leaves `pending_sorted`.

### NIT

#### R2-N1. A config-draft reject is still a non-CAS write
`onboarding/service.py:329` (also `:234`, `apply.py:56`)

- **Problem:** A reject that read `pending` can overwrite a draft that a concurrent apply just claimed and applied. The owner is then told "Draft N rejected. Nothing was changed" while the config changed. This existed before P3, the window is tiny, and the web route refuses drafts.
- **Fix:** `if not tools.store.decide_approval_if_pending(approval.id, "rejected", now):` then reply "already decided".

#### R2-N2. A crash between `claim_draft` and `save_config` strands the draft as approved but not applied
`core/executor.py:681-688`

- **Problem:** Before N13, the decision was the last step, so a crash left the draft pending. Now:
  - The row stays `running` with only a non-external step, so no alert is sent.
  - `_reopen_claimed` ignores `config_draft`.
  - Poll never re-runs `approval:` inputs.
  - A later "N 1" gets "already approved".
- **Impact:** Crash-only. The owner never got "Done", so it is noticeable.
- **Fix:** In `_reopen_claimed`, also handle `kind == "config_draft"` approvals whose outbox row has no done `save_config`. Or, in `service.handle_approval_reply`, re-run `approve()` when the decision is `approved` and no ConfigVersion has `approval_id == id`. The executor resumes from the step log.

#### R2-N3. Web "superseded" says "a newer request replaced it" when nothing replaced it
`app.py:1137`

- **Problem:** The service-gone and cannot-rebuild branches set `superseded` with no successor.
- **Fix:** When `new is None`, return "Nothing was sent; this request was closed (the service is no longer on your price list)."

#### R2-N4. Failed batch recipients are counted but not named, and never retried
`core/owner_mail.py:205-207`, `owner_text.py:392-393`

- **Assessment against rule 11:** Each recipient's send is retried once (`ctx.retry`), audited, and the owner is told the count. Each email is atomic, so nothing is half-sent. Closing the batch with `executed_hash` set is acceptable.
- **Problem:** The owner cannot act on "2 could not be sent" without knowing who the 2 are.
- **Fix:** Pass `r["failed"]` into `plan_result` and list up to 5 addresses: "Not sent to: a@x, b@y. Email them yourself or start a new request."

#### R2-N5. `question_verdict` guards with `assert`
`core/executor.py:164`

- **Problem:** The guard is stripped under `python -O`.
- **Fix:** `if action not in (...): raise ValueError(action)`. The test already accepts ValueError.

### Safety rules 1-15

All rules still hold:
- No new path bypasses the executor.
- No price is taken from outside config. The owner_task plan is re-rendered and compared before any send.
- Disclosure and the rate-limit and pause checks are unchanged on the send path.
- Every new branch writes an audit row.
- No delete or payment capability.
- Config writes go only through the claimed draft.
- No secrets are added, and the subject is now redacted.

### Verdict

Phase 3 cannot be marked done until R2-B1 is fixed. It is a small core-only change plus one test. The NITs can ship.

## Round 3 fix check

Scope: same uncommitted diff plus `tests/test_approvals_p3_r3.py`. Lead run: 2169 passed, 1 skipped, 1 xfail; official Trap Pack 20/20.

Summary: 1 BLOCKING (new, one-line fix), 5 NIT. R2-B1 and all round-2 NITs are CLOSED.

### Round-2 items

| Item | Status | Note |
| --- | --- | --- |
| R2-B1 | CLOSED | "no"/"N 3" on a partial batch calls `stop_batch` (`owner_commands.py:256-262`), which does a check-and-set under `_BATCH_LOCK`. In `owner_mail.py:189-196`, a plan mismatch on an approved row now goes to `_close_partial` (sets `executed_hash`, writes an audit row, ends with CLOSED) instead of `_supersede`. With failed + already, the batch stays open and "no" now works, so the "Say no to cancel" text is now true. The monitor pending list and `needs_you` show partial rows. |
| R2-N1 | CLOSED | `service.py:344` uses CAS, and a lost race tells the real state. |
| R2-N2 | CLOSED for approved drafts | `_stranded` resumes only `approved` drafts that have no ConfigVersion, so a rejected draft can never be resumed. The sweep alert has a new bug: see R3-B1. |
| R2-N3 | CLOSED | Wording for the legacy "cannot be rebuilt" case is slightly off ("service or price changed"). Not worth a round. |
| R2-N4 | CLOSED | Addresses are limited to 5 and pass through `esc` (strips `*_~\``, newlines and Cf characters). The web path strips `[*_]`, and app.js uses no `innerHTML`. `_EMAIL` rejects `,;<>` and whitespace, and `|` is stripped before encoding, so neither can break the split. See R3-N2 for truncation. |
| R2-N5 | CLOSED | `executor.py:164` |

### Lock (`owner_mail._BATCH_LOCK`)
- **All send paths are covered.** Chat, focus, free-text "continue" and web all reach `owner_mail.execute` through `owner_commands.apply`. `execute` holds the lock for the whole run, including `_close_partial` and `_supersede`, and re-reads the row inside it.
- **Re-entrancy is fine.** Nothing in `X.execute`'s batch chain calls `stop_batch` or `execute`. Even if it did, an RLock re-enters in the same thread, so it cannot deadlock.
- **Hang risk:** see R3-N1.
- **Multiple processes:** the lock covers one process only. That is acceptable for the current single-process deployment, and per-recipient outbox keys still prevent double emails across processes.

### Web pass-through
- **Edit:** an approved owner_task with an empty `executed_hash` is refused at `app.py:1114` (`edit_not_supported`).
- **Approve while paused:** refused.
- **Double tap:** gets the same nonce or message id, so it is deduped.
- **A second render's approve:** re-runs `execute`, and the outbox replays recipients already reached. No customer is emailed twice.

### BLOCKING

#### R3-B1. Every replaced config draft triggers a false "approved but not applied" alert
`core/executor.py:1131` (owner: core-builder); test `tests/test_approvals_p3_r3.py:358` (owner: tester)

- **Problem:** For `config_draft` rows, `edited` means *superseded by a newer draft*. See `service.py:231-234`, `apply.py:56`, `web.py:446` and the redirect at `service.py:304`. The claim step only ever writes `approved`, so an `edited` draft has never been claimed and never has a ConfigVersion. `_alert_stranded_drafts` lists `approved + edited`, so OUTBOX_LEASE after any draft edit the owner gets "Config draft #N was approved but not applied (interrupted). Reply 'N 1' to finish applying it."
  - Replying then gets "Draft N is no longer active", so nothing wrong is applied.
  - The alert is false, and it fires in the normal M3 setup flow (owner edits a draft), not only after a crash.
  - On an existing DB, the first sweep sends a burst of these alerts, one per historical edited draft.
- **Fix:**
  - `rows = tools.store.list_approvals("approved")` (drop `"edited"`).
  - Change `test_n2_sweep_edited_draft_gets_one_alert` to assert `_alerts(tb) == []`.

### NIT

#### R3-N1. The lock is held across network sends with no timeout bound
`core/owner_mail.py:150`

- **Problem:** Up to 50 recipients, each retried once, are sent under the lock. If a Gmail call hangs (the default httplib2 setup may have no socket timeout), every later "no", "continue" and web tap on any batch blocks behind it. Customer sends and other approvals are not affected.
- **Fix:** Set a socket timeout on the Gmail client in `tools/` (integrations-builder), or use `_BATCH_LOCK.acquire(timeout=...)` in `stop_batch` and reply "busy, try again".

#### R3-N2. The web result parses a 200-character-truncated audit string
`app.py:1149`, with the source at `owner_commands.py:280` (`r.detail[:200]`)

- **Problem:** With many failed addresses, the last listed address can be cut mid-string, and the "+N more" count is too low. Chat is not affected because it uses the full `r.detail`.
- **Fix:** Log the full detail for `acted` rows, or encode only the first 5 addresses plus a count in `owner_mail.py:241`.

#### R3-N3. Web reports error code `closed` for a partial retry that is still open
`app.py:1155-1157`

- **Problem:** When "continue" sends nothing new (failed + already), or returns ALREADY or the stale text, the result is `409 closed`, but the batch is still open. The message text is accurate. Only the code is wrong.
- **Fix:** Return `closed` only when `detail.endswith(CLOSED)`. Otherwise return `not_done`.

#### R3-N4. Stale comment (tester note a)
`executor.py:1141`

- **Problem:** The comment says notify "raises when paused". `owner_notify` is `pause_blocked=False` (`contracts/actions.py:249-250`), so the alert goes out while paused. That behaviour is correct: pause stops outgoing actions, and owner alerts are meant to reach the owner.
- **Fix:** "raises on send failure -> key stays unset; queued (24h window) returns normally."

#### R3-N5. A repeated "N 1" on an applied config draft gets no reply (tester note b)
`service.py:324-326`

- **Problem:** This existed before P3. Staying silent is right for a duplicated webhook, but an owner who taps again deliberately hears nothing.
- **Fix (optional):** Reply "Draft N is already applied." Message-id dedup already covers true duplicates.

### Tester note c
Stop while paused is correct. It sends nothing and only reduces outgoing mail. No change needed.

### `_stranded` resume
- **Rejected drafts:** cannot be resumed (decision must be `approved`).
- **Applied drafts:** cannot be applied twice, because an applied draft has a ConfigVersion with its id, so `_stranded` returns False.
- **Two concurrent "N 1" taps on a really stranded draft:** the second can hit the fresh-run fallback (`reopen_approval`) while the first is resuming. It then reports "not applied" even though the config was applied, and the draft is left `pending` with a version. Owner commands are effectively serialized, and this needs a crash first, so I am not raising it.

### Safety rules 1-15
Unchanged from round 2:
- No new send path. Stop and close send nothing.
- Every new branch writes an audit row (`owner_task_stopped`, `config_resumed`, `config_ignored`).
- No config write outside the claimed draft.
- No secrets are added.

### Verdict
Phase 3 can be marked done once R3-B1 is fixed. It is a one-word change in `executor.py:1131` plus a one-line change to the test. All NITs can ship.

## Final fix check

Scope: fixes for the Round 3 findings plus `tests/test_approvals_p3_r4.py`. Lead run: 2180 passed, 1 skipped, 1 xfail; official Trap Pack 20/20.

Summary: 0 BLOCKING, 2 NIT (both optional). All Round 3 items are CLOSED.

| Item | Status | Note |
| --- | --- | --- |
| R3-B1 | CLOSED | `executor.py:1131` lists only `approved`. The r4 test checks that an approved stranded draft alerts once and an edited draft never alerts. |
| R3-N1 | CLOSED | `stop_batch` (`owner_mail.py:142`) uses `acquire(timeout=30)`, returns None and changes nothing. `owner_commands.py:259-261` writes an audit row and replies `stop_busy`. It runs in a BackgroundTask thread, not on the event loop, so the 30 s wait blocks no other request. Gmail, Calendar, Docs and Sheets all go through `build_service`. |
| R3-N2 | CLOSED | `app.py:1150-1159` reads `status == "failed"` per-recipient outbox rows for `approval:<id>`. Fan-out sub-actions carry `recipients=[to]` with the same input_id (`executor.py:899-901`). A retried recipient reuses its outbox key, so a later success flips the row to `done` and it drops out of the list. The chat path audits the full detail (`owner_commands.py:284`). |
| R3-N3 | CLOSED | `app.py:1168`: paused -> `paused`, `executed_hash` set -> `closed`, otherwise `not_done`. |
| R3-N4 | CLOSED | `executor.py:1141-1142`. |
| R3-N5 | CLOSED | `service.py:324-328` audits `config_ignored` and replies `OT.already(number, decision)`. A stranded draft still resumes first (line 320). |

### Questions asked
- **45 s timeout:** Behaviour barely changes. Before this fix, `googleapiclient.http.build_http` already set `httplib2.Http(timeout=60)` (DEFAULT_HTTP_TIMEOUT_SEC). The "no socket timeout" premise in R3-N1 was too strong, so this change only shortens 60 s to 45 s.
  - Token refresh: `AuthorizedHttp` refreshes through `Request(self.http)`, which is the same timed client, so a hung refresh also raises after 45 s. That is fine, because callers already retry once and then alert.
  - Uploads: the only thing lost is `build_http`'s `redirect_codes - {308}` (resumable uploads). Nothing in `src/` uses MediaUpload or resumable uploads, so no impact.
  - Sheets reads: they are small range reads, so 45 s is ample.
  - Dependency: `google-auth-httplib2` and `httplib2` come in as dependencies of `google-api-python-client`. They are not pinned in requirements.txt, but they are always installed.
- **Rows whose `action_json` lacks recipients:** handled. `json.loads(None)` raises TypeError, and a missing `args` or `recipients` raises KeyError. An empty list raises IndexError. All three are caught at `app.py:1157` and the row is skipped. A bad split of the audit string raises ValueError, which falls back to "Done.".
- **Message cap:** the worst case is 5 addresses x 254 characters plus about 200 characters of fixed text plus `why` (80), about 1,480 characters. That is under Twilio's `[:1500]` cut (`twilio_whatsapp.py:87`), so even the pathological case is not truncated, and real addresses are far shorter. Telegram's `split_message` splits on lines in 700-character pieces, so it is safe. The web strips `[*_]` and renders as text.

### NIT
#### F-N1. The sign-in profile check does not use `build_service`
`tools/google_auth.py:377`
- **Problem:** It still calls `build(..., credentials=creds)`. That path has the library's default 60 s timeout, so it cannot hang. The fix note's claim of "all Google clients" is slightly off.
- **Fix (optional):** `svc = build_service("gmail", "v1", creds)`.

#### F-N2. The 308 redirect exclusion is lost
`tools/google_auth.py:39`
- **Problem:** The 308 exclusion from `build_http` is lost. This only matters if resumable uploads are added later.
- **Fix (optional):** `h = httplib2.Http(timeout=...); h.redirect_codes = h.redirect_codes - {308}`.

### Safety rules 1-15
- No new send path, config write or secret.
- The new branches (`owner_stop_busy`, `config_ignored`) write audit rows.

### Verdict
Phase 3 can be marked done. There are no BLOCKING findings, and both NITs can ship.
