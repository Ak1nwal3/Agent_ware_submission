# Review: exec-p1 (one Action + one execute() gate)

Scope: uncommitted working-tree diff vs HEAD (19 modified files) and the new files
`src/backoffice/contracts/actions.py`, `src/backoffice/core/executor.py`, `tests/test_executor_p1.py`.
Checked against docs/plans/exec-p1.md, AGENTS.md rules 1-15 and SPEC §7.
I re-ran the suite: `python -m pytest -q tests` gave 1970 passed, 1 skipped, 1 xfailed.

**Result: 0 BLOCKING, 7 NIT.**

## What I verified (no finding)
- **`autonomy_decided=True` callers.** Every caller goes through an existing gate or an owner approval:
  - `act._send` / `act_booking` / `act_clarify` / `act_holding_reply`: the pipeline calls them only after `decide()`, which runs `gates.gate()`. `action == "act"` or `"clarify"`. The holding reply is the M2 mandated reply, same as before.
  - `approvals._execute` / `_reoffer` / `reject_approval` and `records.execute_reschedule`: the owner approved.
  - `records._cancel` / `_reschedule` / `_quote` / `_question`: `R.handle` is reached only when `decision.action == "act"` (pipeline.py:112).
  - `act._mailbox` / `act._sheet` / `sync_client_row` and the `proactive` weekly report row: these ran unconditionally before the refactor, so behavior is unchanged.
  - `proactive._deliver` does not pass the flag, so the executor re-checks `reminder`/`follow_up` against acts_alone. That is consistent.
  - No path bypasses acts_alone.
- **Rollback, retry and alerts (rule 11).**
  - `_h_book`, `_h_cancel`, `_h_reschedule` and `_h_config` are line-for-line moves of the old bodies: retry once, rollback once plus one retry, the same alert texts and the same "failed so poll_once does not double-book" branch.
  - Calendar-hold `ActionBlocked` still propagates to the caller through `unwrap`.
  - `config_change` still restores the old config on any failure.
- **Pause (rule 12, M2 decision).**
  - `owner_notify` and `set_pause` are not pause-blocked.
  - Customer sends and calendar writes are refused with `paused`. The cause is `check_send` for pure sends, or `pause_guard` under the handler.
  - The mailbox now reports `refused/paused` instead of swallowing it, and still never raises to the caller.
- **Disclosure, price and recipient checks.**
  - `_FIELD` maps each policy check to the `compute_self_check` field.
  - `send_reply` adds `slot_free` when `args.slot` is set (executor.py:522).
  - The batch skips tone only. The per-recipient check in `owner_mail.execute` is unchanged: one `execute` per address, each with its own self-check, so `check_send` runs per recipient.
- **Secrets in `execute:*` audit rows.**
  - `body`, `text` and `row` are excluded, except the sheets row. `extra` (approval, cfg, booking) is never logged.
  - `audit()` redacts every field, and Store redacts again. There is no `.env` access; `docs_id` reads env vars by name only and never logs them.
- **Tests.**
  - No test file was deleted.
  - The only edit to an existing test is test_m4_regressions.py, which retargets a monkeypatch from `proactive.self_check` to `executor.self_check`. The asserts are unchanged.
  - The count matches baseline 1939 plus 31 new tests.
- **D4 and D12.**
  - `"flagged: <sorted flags>"` is in decide.py, and `flagged request` is gone from src/.
  - The five `unclear(reason)` signatures are fixed, and `Extraction.unclear` keeps the `"extraction unavailable"` marker.

## Findings

### NIT 1: app.py:348 still sends to the owner directly, and the grep test cannot see it
`_notify_owner_pause` calls `tools.owner.send_to_owner(...)`. Plan criterion 2 says app.py has zero direct sends. The criterion is only green because `_FORBID` (tests/test_executor_p1.py:63) matches `.send(` but not `.send_to_owner(`. The send is not pause-gated, so this is not a safety hole, just an unenforced invariant.
Fix (two parts, different owners):
- runtime-builder: in `_notify_owner_pause`, replace the direct `tools.owner.send_to_owner(...)` call with `res = notify_owner(tools, "From the website:\n" + body, origin="web")`.
- tester: add `send_to_owner` to the `_FORBID` alternation. Allow-list `core/owner_buttons.py`, because the executor's handler calls it.

### NIT 2: executor.py:485 only self-checks `recipients[0]` of a batch
When no `check` is passed, `_check_args` checks only the first address, and `_h_batch` then sends to every address. All live callers pass exactly one recipient plus its own check, so nothing is exposed today. But the gate does not enforce the per-recipient policy the plan requires ("Do not loosen it").
Fix: in `execute`, refuse an `email_customers_batch` whose `len(args.recipients) != 1`, with reason `"one recipient per batch action"`. Or loop `run_self_check` over every recipient in `_h_batch`.

### NIT 3: the caller-supplied `check` is not tied to the action (executor.py:519-521)
`execute(check=...)` trusts any `SelfCheckResult`, even one computed for a different `to`, body, items or slot. Today every caller computes it on the same values, so this is fine for P1. Related: `act_booking` (act.py:49-51) does not put `line_items` into `BookArgs`. If the executor ever has to recompute a booking check, it will refuse any priced body. That fails safe, but it is wrong.
Fix now: pass `line_items=list(items)` through `act_booking` into `BookArgs`. In P3, bind the check to the action hash.

### NIT 4: rate limit and pause are not pre-checked for book, reschedule and cancel (executor.py:528)
`check_send` runs before the handler only for `send_reply` and the batch. For `cancel`, a rate-limited confirmation arrives after the calendar event is already cancelled. The owner is alerted ("cancelled; rate_limited"), so this is pre-existing and accepted, but avoidable. For `book` it causes a create-then-rollback cycle. Plan step 2 also says pause is checked in `execute()` before the self-check; today the tone LLM call still runs while paused.
Fix: right after the autonomy check, if `pol.pause_blocked or pol.rate_limited`, call `check_send(tools.store, cfg, tools.clock, _body_of(action))` for every kind that has a body. For a body-less pause-blocked kind such as mailbox, check `tools.store.is_paused()`. Map `ActionBlocked` to `refused` as line 534 already does.

### NIT 5: owner_notify writes no `execute:` row, and raw `reply` sends write no row at all (executor.py:505, :248)
Plan rule 10 says every `execute()` writes a row. Alerts are audited through `ctx.call`. But `purpose="reply"` and ctx-less sends (`owner_commands._say`, `owner_focus.show`, onboarding `_send`, `owner_intent._say`) leave no trace. That was also true before, so it is not a regression.
Fix: drop the `kind != "owner_notify"` exclusion. Log `purpose=<p> chars=<len(text)>`, which the existing `exclude={"text"}` already keeps text-free.

### NIT 6: the `config_change` handler does not cross-check its inputs (executor.py:441)
`_h_config` applies `extra["approval"]` without checking that it is the draft named in `args.draft_id`, or that it is a pending config draft. `apply.approve` is the only caller and the service already validated the approval, so behavior is unchanged. But the gate's "only a confirmed draft" promise (plan, rule 14 row) is held by the caller, not the executor.
Fix: at the top of the apply branch, add `if approval.id != a.draft_id or approval.status != "pending": raise ValueError("draft mismatch")`. Use the project's actual pending-status value.

### NIT 7: the service switch in app.py:1036 is still a direct `kv_set`
Plan runtime step 2 said to "grep first and report what remains". The service switch is audited (`web_service_switch`) but is not an Action. It is not an external side effect, so this is acceptable for P1. Record it in STATUS as a P4 item, or add a `service_switch` kind later.

## Accepted exceptions (not flagged, per the lead)
Telegram link-flow direct sends, the synthetic web `OwnerInbound`, the `store/config_loader.py` startup seed, the pipeline still creating approvals until P3, `SheetsRowArgs.row_ref` typing, and `OwnerNotifyArgs.buttons` typing.
