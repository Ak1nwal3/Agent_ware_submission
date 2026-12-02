# Review: exec-p2 (persisted outbox with idempotency keys)

Scope: the uncommitted working tree against HEAD `acd936b` (P1 is committed, so this covers only the P2 delta), plus the untracked `channels/queue_delivery.py`, `tests/test_outbox_p2.py` and `docs/plans/exec-p2.md`.
Checked against the plan (including "Owner decisions (recorded)" and the guard table), AGENTS.md rules 7, 10, 11, 12, 13 and 14, and SPEC §7.
Lead's run: 2019 passed, 1 skipped, 1 xfail; official Trap Pack 20/20.

Result: **2 BLOCKING, 11 NIT.**

---

## BLOCKING

### B1. A crashed email action is never resumed and never alerted: the booking is half-sent (rule 11)
`src/backoffice/scheduler/poll.py:17-20` (`_done`), together with `core/executor.py:807-818`.

`_done` skips any message that has audit rows but no `outcome:` row. A crash in the middle of `book`, `cancel` or `reschedule` leaves exactly that state: `tool_call calendar.create_event` rows exist and no final outcome. So after a restart, `poll_once` never sends the mail back through the pipeline. The outbox row stays `running` under the dead runner. Nothing claims it, so the resume logic never runs and the stuck alert is never sent.

I reproduced it with the repo fakes. `crash_at=("send_confirmation","running")`, then a new `_RUNNER`, then `poll_once` again gives:
`events 1, sent 0, alerts 0`, outbox `[('book', 'running', <old runner>)]`.
The calendar event exists, the customer gets no confirmation and the owner gets no alert. The only trace is the monitor card, and only after 5 minutes. This matches the "calendar event created but confirmation failed with no rollback or alert" trap. Plan criterion 19 (the live kill test) would fail. Every crash-resume test calls `X.execute` directly, which is why the suite passes.

Fix (runtime-builder, `scheduler/`):
1. In `_done`, a message with no final outcome counts as **not done** when the outbox has a non-`done` row for that `input_id`. For example: `any(e.input_id == m.id for e in store.outbox_list("running"))`. The pipeline then re-runs, the same key is taken over, and done steps are skipped. A send left `running` becomes a stuck row with one alert.
2. Add a safety net for the case where the LLM picks a different action on the retry, so the `book` key is never visited again. Once per tick (or at startup), go through `outbox_list("running")` for rows whose `runner != executor._RUNNER` and whose `updated_at` is more than one tick old. For each, set `failed` + `result.stuck=row.step`, write an `outbox_stuck` audit row and send the one owner alert. That is the same path as decision 7, reached without a caller.
3. tester: add a test that does a crash, then a new runner, then `poll_once` (not `execute`), and asserts one event, one confirmation or one alert, and no orphaned `running` row.

### B2. The owner-message claim re-runs failed and crashed messages, so a replayed "yes" can still approve the next task
`src/backoffice/core/executor.py:239-262` (`claim_message` / `finish_message`), `core/owner_commands.py:37-46`.

The plan's own guard table says the replay guard removed at `owner_commands.py:334` ("a retried yes must not approve the NEXT focused task") is covered **only** by the message claim. In two cases the claim does not hold:
- `_handle` raises after the approval ran (for example while showing the next task). `finish_message(ok=False)` writes `failed`, and `outbox_claim` re-claims `failed` rows. A redelivery of the same sid then reaches `_handle`, `owner_focus.current()` now points to the next task, and the bare "yes" approves it.
- After a crash, the row is `running` under another runner. `outbox_claim` takes it over and the message runs again, with the same result.

The likelihood is low, because Twilio and Telegram get a 200 before the background task runs. But the old guard covered both cases, the plan promises the same coverage, and the fix is a single line. `test_guard_replayed_yes_does_not_approve_next` only covers the clean `done` case.

Fix (core-builder): make the message claim at-most-once, the same as the owner decision for queued owner messages. In `claim_message`, before `outbox_claim`, add `if tools.store.outbox_get(key) is not None: return False`. Any existing row then means "already seen". The owner's resend carries a new sid anyway. tester: add the two cases (`_handle` raises after the decision; a crash followed by a new runner) and assert that `a2` stays pending.

---

## NIT

**N1. Takeover of a live row from another process (no lease).** `store/sqlite.py:263`. Any `running` row with a different runner is taken over. If `--once` runs while `--loop` is up, and the loop has finished `create_event` but not yet marked `send_confirmation`, both processes send. Today's deployment is one process, so this is a NIT. Fix: take over only when `updated_at < now - lease` (for example 2 minutes); otherwise return `(row, False)`. The same applies to the window between the `outbox_get` and `outbox_claim` calls in `channels/queue_delivery.py:24-32`.

**N2. `claim_message` fails open on any DB error** (`executor.py:249-250`). The Pause/Resume reason does not need a full bypass. Fix: fail open only when the body matches Pause/Resume (pass `msg.body` in). Otherwise return False and let the owner resend.

**N3. Tester observation 1 is valid: the "continue" text counts replayed recipients as sent.** `executor.py:754-755` (`_fanout`) puts replayed `done` rows into `sent`, so `owner_mail.py:128-140` reports "Sent 10 / 14 waiting" for a call that sent nothing. The ported test dropped its `"Nothing sent"` assertion (`tests/test_m2d_owner_tasks.py:529`), so this owner-facing text check got weaker. Fix: in `_fanout`, put `o.replayed` recipients in an `already` list. In `owner_mail`, count only new sends ("Nothing sent now; 10 sent earlier, 14 waiting") and restore the assertion.

**N4. The web decide nonce lives for the whole page load.** `monitor/web/app/app.js:302-306`. After a not-done answer (rate limit, self-check failed on an Edit, 409 paused), the next tap reuses the nonce. The message claim drops it, and `_decide_sync` shows the old result again. A corrected Edit text is then ignored without notice. Fix: `delete NONCES[nk]` when the request settles. A double tap while the request is in flight still shares the nonce, and a later tap on a decided approval is caught by the 409 `already_decided` pre-check. Tester observation 2 is not a finding: that pre-check covers the replayed second web tap.

**N5. The reminder key collides on a same-day reschedule.** `core/proactive.py:253` uses the local *date* of `booking.start`. If the booking moves from 10:00 to 15:00 on the same day after the reminder went out, the key replays as `done` and the customer never gets a reminder with the new time. Fix: use `booking.start.isoformat()` as the discriminator.

**N6. The `sheets_sync` rerun is not idempotent, and the comment says it is.** `executor.py:500-501`. The Clients row from `sync_client_row` contains `now` as `%H:%M`, so the nested `sheets_row` key changes from minute to minute. A crash between `append_row` and `upsert_client` then appends a second Clients row on resume. Fix: key the Clients append on `client_id` (for example `input_id=f"client:{cid}"` with identity `tab`), or leave the timestamp out of the identity.

**N7. `cancel_event` is classed as idempotent, but Google returns 410 on a second delete.** `executor.py:529`, `tools/calendar.py:93`. On a resume after a crash during `cancel_event`, the rerun fails and the owner is told "Cancel failed... Nothing was sent" while the event is already gone and the store is not updated. Fix (integrations-builder): treat HttpError 404/410 as success in `GoogleCalendar.cancel_event`.

**N8. Redaction runs on serialised JSON, and `action_json` is not redacted.** `store/sqlite.py:244-248`. The pattern `KEY|TOKEN|PASSWORD[=:]\S+` can swallow a closing quote, after which `json.loads` fails on read and the key can never be claimed again. The `snapshot_before` config value is also redacted, so a config_change resumed after a crash rebuilds the config from text with `[REDACTED]` in place of 32+ character links or IDs, which is a silent config edit. Separately, `action_json` stores the full `owner_notify` text (approval snippets of customer mail) and owner notes without redaction. Fix: redact leaf string values before `json.dumps`. Do not redact the `snapshot_before` value (store it as a `ConfigVersion` instead if needed). Redact the `text` of `owner_notify` and `docs_append` in `action_json`.

**N9. Fail-closed has no alert.** `executor.py:811-814`. A `book` refused with `outbox unavailable` becomes an `ActionBlocked` that `poll_once` only logs. The mail is retried, so the behaviour is safe, but while the DB is failing the owner is never told (rule 11 "then alert"). Fix: alert once (for example a `kv` flag or the existing `_alert_once` pattern) through the bypassed `owner_notify`.

**N10. `deliver_queued`: an exception inside `send()` leaves the row `running`.** `channels/queue_delivery.py:35`. The row stays `running` under this runner, so the message is never resent and never marked delivered, even though it most likely did not go out. Fix: `try: ok = send(m.body) except Exception: ok = False` so the row becomes `failed` and is retried.

**N11. The `book` identity is empty.** `executor.py:192-213`. With today's callers there is no collision: one email or one approval runs at most one `book`, and two emails in the same thread have different `InboundItem.id`s, so "two services in one thread" is safe. P5 multi-intent (two bookings from one email) would collide and drop the second booking without notice. Record this in the P5 plan: add the service name to the `book` identity.

---

## Verified (no finding)
- **A running external step is never repeated.** `_H.step` raises `_Stuck` for an external step left `running`. `_Stuck` is a `BaseException`, so it passes through every handler's `except Exception`. The row ends `failed` + `stuck`, and later claims return the stored outcome with no new alert. Batch recipients each have their own row. `deliver_queued` skips `running` rows and marks a `done` row's message as delivered.
- **Replaying a done key makes no tool calls inside `execute`.** The claim comes before policy, the replay goes through `_rebuild`, and there is no pause or self-check. Callers then do idempotent mailbox calls, which heal the read flag.
- **Guards:** report, Telegram-empty, onboarding `_find_by_input`, `done_before`, the `dedupe_within` scan and the batch second approval are all covered by the message claim or per-key rows, apart from B2. The reminder re-read (now `get_booking`), the follow-up cap (`proactive.py:323,369`) and `_LOCK` are kept.
- **Fail closed:** customer kinds are refused, while `owner_notify` and `set_pause` still run and are audited (`test_fail_closed_outbox_unavailable`).
- **NIT 2:** each recipient gets its own self-check, send gate and outbox row, and a caller `check` is used only when N == 1. **NIT 4:** the pause/rate pre-check runs before any step or alert. A rate-limited book or cancel comes back `paused`, so the mail is retried on the next poll, and an approval run maps `_LIMIT` to failed with the approval left pending. **NIT 5:** every `owner_notify` writes `execute:owner_notify:<status>` with no text.
- **No `extra=` is left in `src/`.** The `ConfigChangeArgs` validator is in place, and rule 14's pending-draft check still runs on the first run.
- **Ported tests:** no safety assertion is weaker except the dropped "Nothing sent" text check (N3). The `test_m1` rate-limit test now expects no alert and no create or rollback, which is the owner-approved NIT 4 behaviour.
- **Ownership:** every change is within its owner's folder. The contracts change was approved by the owner.
- **Secrets:** `steps` and `result` are redacted (see N8 for the problems with how).

---

# Round 2

Scope: the same working tree, now with the round-1 fixes (`executor.resume_unfinished`, `sweep_orphans`, `poll._unfinished_inputs` and `MAX_RERUNS`, the lease in `outbox_claim`, and `tests/test_outbox_p2_r2.py`). Lead's run: 2045 passed / 1 skipped / 1 xfail; Trap Pack 20/20.

Result: **3 BLOCKING, 4 NIT.** All three BLOCKING findings are in the new resume code. Each fix is a few lines. I reproduced R2-B1 and R2-B2 with the repo fakes through `poll_once`; I found R2-B3 by reading the code. The probes were throwaway tests and are not in the repo.

## Round-1 items verified
- **B1:** fixed for the tested case only, which is a restart *after* the lease. The poll re-runs inputs that have unfinished rows, stuck rows are final with no LLM call, `sweep_orphans` respects the lease, is idempotent and alerts once, and `resume_unfinished` is called first in `pipeline._run` and `approvals._execute`. R2-B1 and R2-B3 below cover the cases that are still open.
- **B2:** fixed (`executor.py:248`). It still fails open on a store error, as accepted.
- **N1:** fixed (`sqlite.py:290`). See R2-N2 for a small gap.
- **N3, N4, N5, N6, N7, N8, N10:** fixed as described.

## BLOCKING

### R2-B1. A resumed action that is refused (still in its lease, rate limit, pause) is recorded as a final `outcome:failed`, so the email is dropped for good with no alert
`src/backoffice/core/pipeline.py:50-59`, `core/approvals.py:77-80`.

`_resume` treats every result other than `done` as `failed` and writes `outcome:failed`. `poll._done` then treats the message as finished, so it never runs again. Two cases reach this:
- **Restart within 10 minutes**, the normal case. The crash leaves `create_event` done and `send_confirmation` not started. After a restart, `poll_once` calls `_resume`, the claim returns `refused in_progress` because the old runner still holds the lease, and `outcome:failed` is written. After the lease ends, `sweep_orphans` skips the row because no external step is `running`, and the poll skips the message because it already has a final outcome. Probe result: `events 1, sent 0, alerts 0`, and the `book` row stays `running` forever. This is the calendar-event-without-confirmation half-send from round 1, still open whenever the restart is quicker than the lease. With a crash at `store_booking` the result is `sent 1, bookings 0, alerts 0`: no booking row, so no reminder.
- **Rate limit.** Poll 1 gives `outcome:paused`, which is correct. On poll 2, `_resume` is refused `rate_limited` and writes `outcome:failed`. The booking email is never retried after the hour passes. Probe result: `events 0, sent 0, alerts 0`, with outcomes `['outcome:paused', 'outcome:failed']`. This is a regression from the behaviour `test_rate_limit_blocks_send_and_rolls_back` describes ("retried on a later poll").

Fix (core-builder): in `_resume`, if any outcome is `refused` with reason `in_progress`, `paused` or `rate_limited` (or `o.result["act"].outcome == "paused"`), write `outcome:paused` and return act outcome `paused`, so the poll tries again on the next tick. In `approvals._execute`, return `failed` with "still finishing an earlier attempt, try again in a few minutes" for `in_progress`. tester: add a crash, then a new runner **with the clock moved less than 10 minutes**, then `poll_once`, then move the clock past the lease, then `poll_once`. Assert one event and one confirmation, or one alert. Also add rate limit → poll → poll (still limited) → limit lifted → poll, and assert one booking.

### R2-B2. `resume_unfinished` also resumes rows where nothing happened yet, with `_PASSED`, so a slot that has been filled since gets booked anyway (rule 6)
`src/backoffice/core/executor.py:879-891` (answers risk 1).

Rows that are refused before their first step (by the pause or rate-limit pre-check), or that were rolled back with `forget()`, are kept as `failed` with **no steps**. They are unfinished and not stuck, so `resume_unfinished` runs them. In `_body`, `resumed` is False for these rows, so the self-check step runs, but it uses the caller's `check`, which is `_PASSED`. The slot, price and customer checks therefore come from a decision that may be hours old. Probe: a rate-limited booking, then the owner fills the slot, then 2 hours pass, then `poll_once` gives `events 1, sent 1, slot_free_now False, llm calls 0`. That is a double booking plus a confirmation for it. On the approval path, the same no-step row (Approve was refused by the rate limit, then the owner taps **Edit**) runs the stored booking instead of the owner's edited reply.

Answer to risk 1: skipping the re-check **is** fine for P2 for rows that have at least one `done` step. The first-writer `action_json` is exactly the action whose check passed. Once `create_event` is done, our own event holds the slot. The send gate (pause, rate limit, disclosure) still runs. A resumed row with done steps cannot send anything the original check did not approve. Rows with no done step have not done anything and must be decided again.

Fix (core-builder): in `resume_unfinished`, keep only rows with `e.status == "running" or any(s.state == "done" for s in e.steps)`. Rows with no steps return `None`, so the full pipeline runs: classify, decide, a fresh self-check, then the same key is claimed again (`outbox_claim` re-claims `failed`, and `execute` writes `new_json` when `row.steps` is empty). tester: add the probe above (rate limited, slot filled, poll) and assert no `create_event` call.

### R2-B3. Approval path: a crash after `create_event` leaves the event on the calendar with no confirmation and no alert
`src/backoffice/core/executor.py:911-913` (`sweep_orphans`) and `scheduler/poll.py:29-42` (answers risk 3).

The rows from an approval run have `input_id="approval:N"`. Only `approvals._execute` resumes them, and only when the owner taps again. The poll never re-runs them, because no Gmail id matches. `sweep_orphans` alerts only when an external step is `running`. A crash between `create_event` done and `send_confirmation` being marked leaves no running external step, so the sweep skips the row. The owner's "1" got no reply, the customer has an event and no confirmation, and nothing tells the owner. The row stays `running` forever, and only the monitor card shows it. This is the same half-send trap, on the path that has no crash test.

Fix (core-builder): in `sweep_orphans`, for an expired row from a dead runner that has **no** running external step but **does** have a done external step, and whose `input_id` the poll will not re-run (`input_id.startswith("approval:")`), send one alert: "I stopped midway on {kind} for approval N; reply 1 to that approval to finish it." Make it once-only with a `kv` flag or by setting `result.alerted`. Leave the row resumable so the owner's tap completes it. tester: add a test for Approve → crash after `create_event` → new runner past the lease → `sweep_orphans` (one alert) → `execute_approval` again (one event, one confirmation, no second alert). Add the same within the lease, where the second tap gets the "try again" text from R2-B1.

## NIT

**R2-N1. The re-run cap counts claims, not progress (risk 4).** `scheduler/poll.py:41`. After the R2-B1 fix, a booking whose `create_event` is done and whose send is rate-limited is re-claimed on every tick. It reaches `attempts > 3` within about 4 ticks and is given up on, with the event still on the calendar. Fix: do not count refusals, `capped if e.attempts > MAX_RERUNS and e.result.get("status") != "refused"`. When an input is capped, also send one owner alert through `owner_notify` (rule 11), not only the audit row and the monitor row.

**R2-N2. Takeover does not refresh `updated_at`.** `store/sqlite.py:295`. After a takeover, the row keeps its old `updated_at` until the first `_mark`. While `run_self_check` (an LLM call) runs, a third runner, or `deliver_queued` in another process, could take the row over again. Fix: add `updated_at=entry.updated_at` to that `UPDATE`.

**R2-N3. Resume makes the owner's newest tap win only when nothing was done.** `approvals.py:77`. After the R2-B2 fix, a row with a done `create_event` is still resumed when the owner's newer tap is **Edit**. That completes the booking, which is the safe choice because the event exists, but the owner gets "Resumed the interrupted action." and no word about the edit. Fix: when `edit_text` is set and a resume happened, say "Finished the booking you approved earlier; your edit was not sent."

**R2-N4. Full scans of the outbox on every tick and every input.** `poll.py:34` and `executor.py:883` each call `outbox_list(None, 100000)`. Rows are never deleted. This is fine for the demo. Later, add `outbox_list_unfinished()` or an `input_id` filter in the store.

## Risks asked about, other answers
- **Double booking or double send after a crash:** none found. A running external step always ends in `_Stuck` (one alert, never repeated). A poll re-run inside the lease gets `in_progress` and makes no tool calls. Its only problem is that the email is dropped (R2-B1). Replays of done keys make no calls. The only double booking found is the stale-check path in R2-B2.

---

# Round 3

Scope: the same working tree, now with the round-2 fixes and `tests/test_outbox_p2_r3.py`. Lead's run: 2058 passed / 1 skipped / 1 xfail; Trap Pack 20/20. I found these by reading the code. I wrote no probes.

Result: **1 BLOCKING, 4 NIT.**

## Round-2 items verified
- **R2-B1:** closed. `pipeline._resume` (`pipeline.py:57-58`) maps `in_progress`, `paused` and `rate_limited` refusals to `outcome:paused`, so the next poll retries. `approvals._execute` (`approvals.py:77-85`) returns "Still finishing..." for `in_progress` and "Held for now..." for pause or rate limit. In both cases the approval stays pending. The follow-up in `poll.py:30-45, 122-123` is correct: any `failed`+`stuck` row puts its input in `stuck`, and the poll skips that input before the cap and `_done` checks.
- **R2-B2:** closed. `resume_unfinished` (`executor.py:885-887`) keeps only rows that are `running` or have a `done` step. Pre-check refusals and rolled-back rows (no steps) go through the full pipeline with a fresh self-check. See R3-N3 for the small window that remains.
- **R2-B3:** closed for approval rows (`executor.py:917-931`). The alert goes out once, using `result.alerted`. The row stays `running` and can be resumed, and the owner's next tap takes it over after the lease. See R3-B1 for the same gap on Gmail rows.
- **R2-N1:** closed. A pre-check refusal sets the row to `pending` with `attempts - 1`, so the count is unchanged (`executor.py:860-861`). A capped input gets one alert through `notify_owner`, deduplicated by the `rerun_capped:` kv key (`poll.py:124-130`).
- **R2-N2:** closed (`sqlite.py:296-298`).
- **R2-N3:** the executor text is fixed, but the owner never sees it. See R3-N1.
- **R2-N4:** only partly closed. See R3-N2.
- **Tester note (`_unfinished_inputs` has no `status != "refused"` exemption):** this no longer matters. "refused" is never a row status. Pre-check refusals restore `attempts`, and in-lease `in_progress` refusals never claim the row, so neither one counts toward the cap. Any other refusal writes a final outcome (`failed` or `asked_owner`), so `_done` stops the re-run before the cap is checked.

## BLOCKING

### R3-B1. A Gmail-input row with a done `create_event` is resumed only while the email is still unread, so a read email means an event with no confirmation and no alert (rule 11)
`src/backoffice/core/executor.py:917-919` (`sweep_orphans`), together with `scheduler/poll.py:112` (`list_unread`, query `is:unread in:inbox`).

Here is the sequence. The process crashes after `create_event` is done and before `send_confirmation` is marked. The row is `running` and has no running external step. `sweep_orphans` alerts only when `input_id.startswith("approval:")`. A Gmail row is left for the poll to resume. But the poll walks only `list_unread(20)`. If the email is read before the restart plus the lease, or pushed out of the newest 20 unread emails, the poll never sees it again. It never resumes the email, never caps it and never alerts. Ways the email gets read:
- the owner opens it in Gmail. This is likely when the process dies overnight and is restarted in the morning.
- another client marks it read.

The customer then has a calendar event and no confirmation. The owner gets no message, and only the monitor card shows the problem. This is the same half-send trap as R2-B3, through the Gmail path. The capped-input alert (`poll.py:124`) has the same blind spot, because it also runs only for emails that are still listed as unread.

Fix (core-builder, one condition): in `sweep_orphans`, drop the `row.input_id.startswith("approval:")` test. Every expired row from a dead runner that has a `done` external step and no running one then gets one alert, deduplicated by `result.alerted` as now. Choose the alert text by prefix:
- for `approval:` rows, keep the current text.
- otherwise, say: "I stopped midway on {kind} for email {input_id}: {done steps} happened, the rest did not. I'll finish it on the next poll while the email is unread in the inbox; if you have read it, mark it unread or reply to the customer yourself."

The poll still completes the row if the email is unread, so this adds no double send. tester: add a test that does a crash after `create_event`, then marks the message read in the fake, moves past the lease and calls `poll_once`, and asserts one alert. Add a second test that does the same but leaves the email unread, and asserts one confirmation and one alert, with no second send.

## NIT

**R3-N1. The owner still sees "reply sent" after an Edit that was overridden.** `src/backoffice/core/owner_commands.py:314`. For `choice == "2"` with outcome `acted`, the owner gets `OT.edited(aid, sender)`, which says "#N reply sent. Your text went to X." It ignores `r.detail`, which says "Resumed the interrupted action. Your edit was not sent." The owner is therefore told the opposite of what happened. Also, `decide_approval` records `edited`. Fix: when `r.detail.startswith("Resumed")`, send `OT.approved(aid, r.detail)` and record `approved`. tester: run the R2-N3 case through `handle_owner_message`, not through `execute_approval`.

**R3-N2. The "!done" scan does not use the index, and `resume_unfinished` still reads the whole table.** `store/sqlite.py:322` runs `WHERE status!=?`, and SQLite does not use the `outbox_status` index for `!=`. `executor.py:885` still calls `outbox_list(None, 100000)` and parses every row's JSON for every email that `_run` processes. This is fine for the demo. Later, use `status IN ('running','pending','failed','queued')` and add `outbox_list_for_input(input_id)` with an index on `input_id`.

**R3-N3. A row that is `running` with no steps is resumed with `_PASSED`.** `executor.py:887`. The window is from the claim to the first `_mark`. That window has no LLM call, because the booking and reply callers pass their own `check`. On the approval path, though, the resume runs at the owner's next tap, which can be hours later, and it gets no fresh slot check. It also runs the stored action instead of an Edit. Fix: for rows with no `done` step, run `run_self_check` instead of passing `_PASSED`. Alternatively, treat a row that is `running` with no steps and past its lease the same way as a row with no steps, which means deciding it again.

**R3-N4. A crash before the first outbox row still drops the email without notice (this predates P2).** `poll.py:17-23` (`_done`). Audit rows with no final outcome and no unfinished row count as done. A crash during classify or decide therefore never re-runs the email. Fix (P3): count `not finals and not unfinished` as done only when an outbox row exists for the input. Otherwise re-run it, and the cap bounds the number of re-runs.

# Round 3 fix check

Scope: `sweep_orphans` and `resume_unfinished` in `core/executor.py`, the overridden-edit reply in `core/owner_commands.py`, `outbox_list` and the `outbox_input` index in `store/sqlite.py`, `tests/test_outbox_p2_r4.py` and the ported tests. Lead's run: 2062 passed / 1 skipped / 1 xfail; Trap Pack 20/20. I found these by reading the code. I wrote no probes.

Result: **1 BLOCKING, 2 NIT.**

## Verified
- **R3-B1 (read and unread):** closed. The `approval:` prefix test is gone (`executor.py:918-920`). Every expired row from a dead runner that has a done external step and no running one gets an alert, whether or not the email has been read. Unread: the poll resumes the row and the done `create_event` is skipped (`step()`, `executor.py:322-325`). `test_r3b1_unread_email_alert_once_and_poll_resumes` shows one event and one confirmation.
- **No double alert:** `alerted: True` is saved before the alert is sent, and a failed save skips the alert (`executor.py:921-925`). So the alert goes out at most once. If the send itself fails, the alert is lost. This is the accepted at-most-once trade-off.
- **No external step re-runs:** the sweep never runs a step. A resume skips steps that are done, and a running external step still goes to `_Stuck`.
- **R3-N1:** closed. When a resume overrode the edit, the owner gets `OT.approved(aid, "Resumed the interrupted action. Your edit was not sent.")` and the approval is recorded as `approved` (`owner_commands.py:313-316`). The test goes through `handle_owner_message`.
- **R3-N2 (`!done`):** same row set. `IN` lists every `OutboxStatus` except the excluded one. Both `!=` and `IN` leave out NULL, and any other value would fail `OutboxStatus` validation anyway.

## BLOCKING

### R3F-B1. The new email-row alert says "A calendar event exists. I will send the confirmation" even when the confirmation (or reply) was already sent, which invites the owner to reply to the customer a second time
`src/backoffice/core/executor.py:931-939`.

The non-approval branch now fires for every row with any done external step, but the text is always the booking-before-confirmation text. The window in which this goes wrong is wider than R3-B1 itself. A crash in `store_booking` or `sheets_sync` (`executor.py:498-505`, and `sheets_sync` is a Sheets network call) leaves `create_event` and `send_confirmation` both done. `test_b1_crash_at_idempotent_step_poll_resumes_and_completes` now expects exactly this alert. In that case the owner reads "I will send the confirmation automatically ... if this email is already read, check the monitor page or Calendar before replying". The owner sees the event in Calendar and the email marked read, and replies to the customer, who then gets a second email. The same wrong text goes out for `send_reply`, `send`, `append_row` and `docs_append` rows, and for `cancel` or `reschedule` rows, when the crash lands between the step's `done` and the final save. For those rows the claim "A calendar event exists" is false.

Fix (core-builder): build the text from the steps that are done.
```python
done = {s.name for s in row.steps if s.state == "done"}
if done & {"send_confirmation", "send_reply", "send"}:
    msg = (f"I was interrupted after the customer email for {OT.esc(who, 120)} was sent ({row.kind}). "
           "Do not reply again; only record-keeping is left and I'll finish it on the next poll if I can.")
elif "create_event" in done:
    msg = <current text>
else:
    msg = f"I was interrupted on {row.kind} for {OT.esc(who, 120)}: {', '.join(sorted(done & _EXTERNAL))} happened, the rest did not."
```
tester: crash at `("store_booking", "running")`, mark the email read, move past the lease and sweep. Assert one alert that contains "Do not reply again" and does not contain "I will send the confirmation". Also tighten the alert assertion in `test_b1_crash_at_idempotent_step_poll_resumes_and_completes` in the same way.

## NIT

**R3F-N1. `resume_unfinished` is not a per-input lookup.** `executor.py:886` runs four status scans with `LIMIT 1000` each and filters by `input_id` in Python. The new `outbox_input` index is never used. Terminal `failed` rows pile up, so after more than 1000 of them, a `failed` row of this input that has a done step can fall outside the scan. That row is then never resumed. This is fine for the demo. Fix in P3: architect adds `outbox_list_for_input(input_id)` to the `contracts/db.py` protocol, and runtime-builder backs it with `WHERE input_id=?`.

**R3F-N2. Dropping the `sweep_orphans(tb) == 0` check was not needed.** `tests/test_outbox_p2_r2.py:88`. `sweep_orphans` still counts only stuck rows, and the alert branch does `continue` without incrementing `n`, so the result is still 0 in this case. The check guards against an alert-only row being counted as stuck, or marked stuck. Restore it: `assert X.sweep_orphans(tb) == 0`. No other assertion in r4 or in the ported tests is weaker. The R3-B1 tests check alert count, sent mail and event count after a second sweep and a poll.
