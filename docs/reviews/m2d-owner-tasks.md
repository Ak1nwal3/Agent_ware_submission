# Review: M2d owner tasks (focus, swipe, router, notes/research, email_customers)

Plan: docs/plans/m2d-owner-tasks.md. Scope: uncommitted M2d diff on master (owner-menu split already reviewed).
pytest: `python -m pytest -q` -> 396 passed.

Verdict: 2 BLOCKING, 7 NIT.

## BLOCKING

### B1. A duplicated "yes" webhook approves the next task, which the owner never saw (rules 5, 14)
`src/backoffice/core/owner_commands.py:222-229` (owner: core-builder)
The decision-word path has no MessageSid replay guard. After "yes" approves task 1, `decide()` auto-advances focus
to task 2 (`advance`, line 122). If Twilio delivers the same "yes" again (same MessageSid), it targets the new focus
and approves task 2. I reproduced it with the repo fakes: three pending approvals, `pending`, then `yes` (mid=SMdup)
sent twice -> `['approved', 'approved', 'pending']`. `continue` on an `owner_task` has the same gap: a replay sends the
next batch. The explicit `<id> 1` path was safe because a replay sees "already decided". Focus removes that safety.
The webhook (`app.py:108-133`) does not dedupe either. The plan asks for a retry guard (Slice B intro) and states
"never approve a stale/unknown task".
Fix: dedupe owner commands on MessageSid once, at the top of `_handle`, before any routing:
```python
if msg.message_id and st.audit_rows(iid):   # same Twilio MessageSid already handled
    return
```
(Every branch audits under `iid`. Onboarding's `:edit` sub-ids differ, so they are not affected.) Add one test:
the same mid sent twice approves one task only.

### B2. Adding the Docs scope makes Gmail/Calendar open the consent flow at startup
`src/backoffice/tools/google_auth.py:10-11,32` together with `tools/gmail.py:29` and `tools/calendar.py:19`
(owner: integrations-builder)
`SCOPES` now includes `documents`, and `get_credentials()` defaults to `SCOPES`. If the saved token lacks the scope,
line 32 skips the token and calls `flow.run_local_server()`. `build_tools()` builds Gmail before
`_build_docs_or_none` runs, so with an old token the app hangs at startup waiting for a browser consent. An
unattended run never starts, and the careful guard in `app._build_docs_or_none` has no effect.
Fix: keep `BASE_SCOPES = [gmail.modify, calendar]`. Have gmail.py and calendar.py call
`get_credentials(BASE_SCOPES)`. `SCOPES = BASE_SCOPES + [documents]` stays the default for `__main__` and docs.py,
so re-running `python -m backoffice.tools.google_auth` still grants all three.

## NIT

1. `src/backoffice/core/owner_mail.py:310-327`: a crash or restart mid-run leaves the approval pending with nothing
   recorded, so the next "yes" re-mails recipients who already got the email. Fix: before sending, skip `to` if
   `audit_rows(f"owner_task:{ap.id}:{to}")` already has a `tool_call` row for `gmail.send`.
2. `owner_mail.py:314`: `self_check` makes one tone LLM call per recipient (up to 50) for the same body. Fix: run
   the tone check once per run. Keep the per-recipient code checks.
3. `owner_mail.py:221`: `svc.price:,.0f` rounds fractional prices (12.50 shows as 13). Self-check then fails, so
   this fails safe, but email_customers can never send for such a service. Fix: use the same price formatter as
   the booking email renderer.
4. `owner_commands.py:240-243`: if a draft is open, focus is empty and the router returns `task_reply`, the owner
   gets "Which task?" instead of having the answer go to onboarding. Fix: when `target is None and open_draft`,
   send `task_reply` down the onboarding branch (line 249).
5. `owner_commands.py:238`: the router's TASK context includes `action_proposed`, which can contain text taken
   from a customer email. Its effect is limited: the router only picks an enum, and email_customers needs the owner
   to confirm a preview. Fix (optional): pass only `target.kind` plus the service name.
6. `owner_intent.py:121-129` + `tools/docs.py:359-363`: retries are nested (2 x 2), so a slow `create_doc` can
   create up to 4 docs. Fix: drop the retry in `_write` for `create_doc`, or the one in `GoogleDocsClient._run`.
7. `owner_focus.py:346-352`: `show()` sets focus before sending, and keeps it even when the send raises. A "yes"
   within 30 min could then act on a card the owner never received. Fix: call `set_focus` only after a send that
   returns `sent` or `queued`.

## Checked, no finding
- Stale focus (TTL 30 min via `tools.clock`), focus on an approval already decided, no focus, and swipe on a decided
  sid all refuse to approve (they answer "Which task?" or "already decided"). An explicit id beats swipe and focus.
  A remainder task takes focus, with no double advance.
- email_customers: recipients come only from `store.list_clients()`, with opt-outs (`client_said_no`/`stopped`)
  removed, the owner's own address removed, and a cap of 50. Price comes from live `tools.config` at execute time.
  Each email gets `check_send` (pause, rate limit, disclosure) plus self-check, and is audited per recipient.
  Discounts and amounts not on the list are caught by `compute_self_check`. Paused or rate limited before any send
  -> stays pending. Rate limited mid-run -> a remainder approval is created.
- research: `web_search` is only in `OpenAILLM.research`, which is only called from the owner path. The result is
  only escaped to the owner and appended to the Research doc. It never reaches config, approvals, recipients or
  the email note. The question goes through `safe_text` (secrets redacted) first.
- Docs: no delete or rewrite API. A body line that imitates the entry marker gets a leading space, and the heading
  is forced onto one line. GuardedDocs blocks `append`/`create_doc` while paused. Read is not blocked.
- Router: invalid output, an exception or confidence below 0.5 -> menu. `setup_change` passes the owner's original
  text to onboarding, which still requires a confirmed draft. The open-draft precedence matches plan step 9:
  honouring add_note/research while a draft is open is fine, because neither can touch config.
- Only the owner reaches any of this (webhook owner check unchanged). Test changes only adapt greeting/commands text
  and add router verdicts. No assertions were weakened.

---

# Round 2

B2 closed: `google_auth.py:10-11` adds BASE_SCOPES, Gmail and Calendar ask only for it, a token with more scopes is
accepted, and a refresh keeps the saved scopes. `docs.create_doc` no longer retries. NIT1, NIT2, NIT3 and NIT6 are
fixed. Tests went from 396 to 407 and no assertions were weakened. All 407 pass. Without the guard, the three new
B1 tests would fail: focus moves to a2 or the remainder, so the replay would act on it.

B1 is only partly closed. The guard works for action and owner_task approvals. It misses two cases.

## BLOCKING

### R2-B1. A replayed "yes"/"no" on a focused config draft still acts on the next task
`src/backoffice/core/owner_commands.py:224` (owner: core-builder)
The guard checks `st.audit_rows(iid)`, and `iid = "whatsapp:<MessageSid>"`. For a config_draft, `apply()` (line 140)
writes no `log()` row. It calls onboarding instead, and onboarding audits under the raw `inbound.message_id`
(`onboarding/service.py:52`, `_item`), with no `whatsapp:` prefix. After the draft is approved, `decide()` advances
focus to the next task. A Twilio retry of the same "yes" finds no rows under `iid`, so `decide(next_task, "1")`
approves a task the owner never saw. This is the original B1 bug, on the setup path.
Fix: check both keys:
```python
if msg.message_id and (st.audit_rows(iid) or st.audit_rows(msg.message_id)):
```
Add a test: a draft is focused, another task is pending, and the same mid "yes" is sent twice. The second task must
stay pending.

### R2-B2. A replayed free-text task reply (router path) acts on the next focused task
`src/backoffice/core/owner_commands.py:236-251` (owner: core-builder)
Free text such as "change it to 3pm" or "go ahead and send it" skips the `word` guard. It goes through the router,
then `task_reply`, then `decide(target.id, ...)`, where `target` is the focused task at replay time. Twilio retries
when the webhook is slow, and this path makes an LLM router call, so a retry is likely here. The replay then edits
or approves the next task. An edit on an `action` approval sends the owner's text to the wrong customer.
Fix: move the guard (with both keys from R2-B1) to just after `target` is computed, at line 221, before `word`.
That one guard then covers the decision words, the draft correction, the router and add_note/research. Every branch
already writes an audit row under `iid` or under the raw mid before it returns. The only exception is the empty-text
reply, which does nothing. The explicit `<id> N` path stays above the guard, so it still answers "already decided".
Swipe replies are safe: `sid_target` points at the same, already-decided approval. Add a test: an action is focused
and the same mid sends a router `task_reply` edit twice. Only the first approval changes.

## NIT
None new.

Ready to commit: no (R2-B1 and R2-B2 are one small change in core/owner_commands.py, plus 2 tests).

---

# Round 3 (replay guard only)

R2-B1 and R2-B2 are closed. `core/owner_commands.py:221-222` now has one guard. It runs after `target` is computed
and before `word`, and it checks both `iid` and the bare sid. The explicit `<id> N` path (line 211) stays above it,
so a replayed `<id> 1` still answers "already approved" (test at line 723). pytest: 414 passed.

## Every branch below the guard writes an audit row, so a replay is caught
- Decision word, no target: `log(owner_no_target)`. With a target, `decide()` calls `apply()`. Every action and
  owner_task branch logs under `iid`. A config_draft goes to onboarding, which audits under the bare sid
  (`service.py:52`). The new second key covers that.
- Draft correction, open-draft fallbacks and setup_change: onboarding audits under the bare sid.
- Router `task_reply` with edit/approve/reject: goes through `decide()`, as above.
- chat: `log(owner_greeting)`. Unhandled or unclear: `log(owner_help)`. `owner_intent.handle`: every handler audits
  under `item` (iid), and it has its own `done_before` guard as well.
- Branches with no audit row: the empty-text reply, `which_task` inside `task_reply` (line ~246, 248), and an
  owner_task with choice "2" (`plan_edit`). These branches only send a reply and change no state or focus, so a
  replay just repeats the same reply. Not a safety issue. See NIT R3-1.

## Would the new tests fail without the guard?
- Draft yes/no (697, 706): yes. After the draft is decided, `decide()` advances focus to booking `a`. The replay then
  approves or rejects `a`, so `dec(a) == "pending"` fails. With the Round 2 guard (iid only), they also fail, because
  onboarding wrote rows only under the bare sid.
- Router edit (713): yes. Focus moves to `a2`, the replay edits it, and `mail.sent` becomes 2.
- Router instructions (730) and chat/unclear (746): these would likely still pass without the new guard, because
  `owner_intent.done_before` already dedupes those handlers and chat/unclear change no state. They are useful
  regression tests, but they do not prove the new guard works. That is fine.

## BLOCKING
None.

## NIT
- R3-1. `owner_commands.py` `which_task` replies inside `task_reply`, and owner_task `plan_edit`, write no audit row
  (rule 10). Fix: add a `log("owner_no_target"...)` or `log("owner_task_edit_prompt"...)` before each `_say`.
- R3-2. A replayed `skip` (above the guard) moves focus forward twice. The owner is still shown the newest card, so a
  later "yes" acts on what they last saw. Low risk. Optional fix: move the guard above the read-only/skip block.

Ready to commit: yes.
