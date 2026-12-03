# Review: exec-p4 (email authenticity, blocklist, signed owner proof), round 1

Scope: the uncommitted P4 diff (`git diff --ignore-cr-at-eol`) against docs/plans/exec-p4.md (owner decisions D1-D6, Q5-Q9, the lead's free-mail fix), AGENTS.md rules 3, 4, 8, 9, 10, 12, 13, 14, 15, and SPEC section 7.
Lead's run: 2295 passed, 1 skipped, 1 xfail; official Trap Pack 20/20.

Result: **1 BLOCKING, 11 NIT.**

## What was checked and is correct
- **Mint allowlist (D1):** `mint_proof` is called only in `app.py` (Twilio after signature + `is_owner`, Telegram after secret + `is_owner` and not on the link-flow branch, web only inside `_authorize`-guarded routes). A grep test locks this in.
- **Entry gate:** `handle_owner_message` runs `accept` before `claim_message`, so a refused message is not burned. It binds the proof subject to `from_number` for telegram and twilio. On refusal it writes an audit row with the code only (never the MAC) and sends no reply.
- **Executor gate:** sits after the origin check and before the fan-out, the claim and every tool call. `owner_notify` is exempt. A row with a done step is let through as a resume. Scheduler and email origins never need a proof.
- **Context variables:** no thread hops under `core/` or `onboarding/`. The webhook background task and `_decide_sync` carry the proof as an argument, not through the context. `_web_scope` is entered inside the thread-pool function, so the context variable is set in the right thread. Approvals, onboarding apply, `owner_mail`, `owner_intent` and fan-out sub-contexts all run inside the command scope.
- **Nonce table:** expired entries are pruned on every `accept`, and the table is capped at 10 000.
- **Web subject rule:** `channel == "web"` can't be abused. Only `app.py` mints, and only behind a session. `from_number` gives no authority.
- **Rule 13:** the key is never stored or logged. Neither the proof nor the MAC appears in audit rows or logs; I grepped `log.*` for msg/form/inbound. `auth_detail` and `reply_to_header` are escaped in owner text and are not audited. The blocked-sender audit row records only the domain.
- **Reply-To:** never used as a recipient. Replies go to the header sender (`item.sender` / `aa.reply_to`).
- **Free-mail rule:** `SHARED_MAIL_DOMAINS` is handled correctly in both `is_trusted_sender` and the own-address refusal in `_h_blocklist`.
- **D5 and D6:** `from_me` and the loop guard follow D4/D5. A spoofed spam stays ignored (gate exemption). A spoofed complaint gets no holding reply. `unverified_sender` forces `ask_owner` for clarify, quote and booking (the gate's `elif` runs before the `act` branch).
- **Blocklist:**
  - Matching handles plus-addressing, case and subdomains on a label boundary.
  - The built-in no-reply patterns live in code.
  - Adding is refused for the business's own address and domain, owner domains and known contacts.
  - A draft can't touch it: `DRAFT_FORBIDDEN` is honoured in both `apply_draft` and the web staging filter.
  - Each change is persisted as a `SETUP_FIELD` with a `ConfigVersion`, so undo works. A failed write is rolled back.
  - Blocked senders get no client row. Follow-ups and reminders skip them, and the daily summary counts them.
- **Service switch:** goes through `execute` with origin web and a proof. `svc_off` is written only in the executor.
- **Blocklist web routes:** POST requires a local session plus `_authorize` (CSRF check), and returns 422 for invalid input and 409 when refused. GET requires a session. The monitor builds entries with text nodes, not HTML.
- **Test helpers:**
  - `owner_cmd` mints for the message's own `from_number`, so non-owner tests still go through the real `is_owner` check in `_verify`.
  - Nothing in `src/` switches enforcement off for tests (no PYTEST or TESTING switches).
- **Criterion 24, checked by hand:** I ran a scratch test where the proof expires after recipient 1 of 3. Result: 1 sent, 2 waiting, the approval stays claimed, and "continue" with a fresh proof sends exactly the remaining 2. So the code is right, but the test is missing (B1).

## BLOCKING

### B1. Criterion 24 (proof expires mid-batch) has no test
- **Where:** tests/test_p4_wave3.py (the test is absent). The behaviour lives in core/executor.py:968-989 (`_fanout`) and core/owner_mail.py:231-247.
- **What's wrong:** the plan's "Done =" needs criteria 1-29 green. Criterion 24 ("a batch that outlives the TTL stops with a clear reason and the 'N sent, M waiting' text, and a new tap finishes it") has no test. The partial-send path for this cause can regress silently: a future change to `_fanout` or to `owner_mail`'s reopen/claim logic could re-send to recipients or lose them, and nothing would catch it.
- **Fix (tester):** add this test (it passes today):
  ```python
  def test_batch_outliving_proof_ttl_stops_partly_sent_and_continue_finishes(monkeypatch):
      tb = mail_tb(["ada@example.org", "bola@example.org", "cy@example.org"]); preview(tb)
      real, realnow = tb.mail.send, P._now
      def slow(*a, **k):
          r = real(*a, **k); monkeypatch.setattr(P, "_now", lambda: realnow() + timedelta(minutes=11)); return r
      tb.mail.send = slow
      out = joined(say(tb, "yes"))
      assert len(tb.mail.sent) == 1 and "2 waiting" in out and "expired" in out.replace("_", "")
      monkeypatch.setattr(P, "_now", realnow); tb.mail.send = real
      say(tb, "continue", mid="SMc2")
      assert sorted(m["to"] for m in tb.mail.sent) == ["ada@example.org", "bola@example.org", "cy@example.org"]
  ```

## NIT

### N1. The owner is told "blocked by self-check" when the real cause is an expired proof
- **Where:** core/owner_mail.py:236-238.
- **What happens:** the owner sees `2 waiting - say continue. (blocked by self-check: x@y: owner proof missing/invalid (ownerproofexpired))`. The underscores are eaten by the markdown escaping, and it was not a self-check.
- **Fix:** map any stop that contains `owner_proof_` to a plain "this took too long; say continue to send the rest" before the self-check fallback.

### N2. The proof is accepted before the command lock, so time spent waiting uses up the TTL
- **Where:** core/owner_commands.py:42-52.
- **Scenario:** a command queued behind a long one (a 10-minute or longer batch or transcription) is accepted, then refused by the executor once inside, and the owner gets "command failed" for, say, "pause".
- **Fix (optional):** accept inside `_LOCK`, or note this as a known limit (risk 6).

### N3. An approval run can expire between its actions, leaving records half-written with no explicit alert
- **Where:** core/executor.py:1025, approval runs in approvals.py:333.
- **Scenario:** on approve, `book` finishes (event and confirmation sent). If the proof then expires, the following `mailbox` label and `sheets_row` record are refused. No customer email is half-sent, but the record is lost.
- **Fix:** let a run continue once its first owner-origin step was authorised. For example, have `_proof_refusal` treat the same `input_id` with a done outbox row as authorised. Or alert the owner when a follow-on action is refused with `owner_proof_`.

### N4. `parse_auth` accepts `dmarc=pass` without checking that its domain matches the From domain
- **Where:** tools/mail_auth.py:65.
- **Scenario:** our `parseaddr` and Gmail read a different From (two From headers, or a `parseaddr` bug on older 3.11 patch releases, CVE-2023-27043; 3.12.7 here is strict). Gmail's pass for the attacker's domain then becomes `auth=pass` for the business address. That clears `unverified_sender` and makes `from_me` true, so the loop guard silently drops the email.
- **Fix (one line):** store `header.from` for dmarc and require `dmarc == "pass" and _aligned(dmarc_from, f)`, the same rule as dkim and spf.

### N5. `parse_auth` skips other hops' headers that sit above Gmail's
- **Where:** tools/mail_auth.py:29-39.
- **What happens:** it takes the first `mx.google.com` header even when other hops' headers are above it. Mail that reaches Gmail without a Gmail stamp (Gmail's "Check mail from other accounts" fetcher, or IMAP/API insert) can carry a sender-written `mx.google.com; dmarc=pass` that wins.
- **Fix:** use only the very first Authentication-Results header and return "none" if it is not `mx.google.com`. Otherwise, document this in SAFETY.md as a known limit.

### N6. "block list" gives the wrong reply, and trailing punctuation is rejected
- **Where:** core/owner_commands.py:25 and :183.
- **What happens:** `_BLOCKLIST` is checked before `_BLOCKLIST_VIEW`, so "block list" parses as "block the address `list`" and gets the "not an address" reply. Also, `(\S+)` swallows a trailing `.` or `!`, so "block @spam.com." is rejected as invalid.
- **Fix:** test `_BLOCKLIST_VIEW` first and change the capture group to `(\S+?)`.

### N7. A blocked invoice gets the invoice label, not the blocked label
- **Where:** core/pipeline.py:115 (the log_document path through records.py:180).
- **What happens:** plan criterion 12 says "label backoffice/blocked", but the code labels it `backoffice/invoice` (or `backoffice/receipt`). test_invoice_from_blocked_sender_is_still_logged doesn't assert the label.
- **Fix:** either add the blocked label after logging, or amend the plan. Then assert the label in the test.

### N8. Approving a card created before a block still emails the newly blocked sender
- **Where:** core/approvals.py:333/359.
- **What happens:** the blocklist is checked in the pipeline, proactive and owner_mail, but not in the executor. The owner approves explicitly, so this is low risk, but the plan says "nothing is sent to it from any path".
- **Fix (optional):** check `blocked_by(to)` in `_h_send_reply` and `_h_book`.

### N9. The monitor's approval cards and activity rows don't show the auth line or the Reply-To difference
- **Where:** monitor/views.py:356-386, app.js.
- **What happens:** plan 5.3 asks for both. Today the web shows only the `unverified_sender` flag.
- **Fix:** add `auth`, `auth_detail` and `reply_to_header` from `load_bound(ap)` to `approval_item`, and render them as text.

### N10. Some crash and restart criteria are only partly tested
- **Where:** tests/test_p4_wave3.py:380.
- **What's missing (criteria 21 and 23):**
  - The restart test doesn't create an approval card before the reload, and doesn't check that an outbox row with a done step resumes without a proof.
  - Nothing checks that `sweep_orphans` executes no owner-origin row.
- **Test leakage:** `importlib.reload(P)` leaves a new key and a new `ProofError` class for the rest of the session, which can leak into later tests.
- **Fix:** add the two asserts, and restore `P._KEY`/`_accepted` with monkeypatch instead of reloading.

### N11. `as_web_owner` wraps two scheduler-path tests in a web proof
- **Where:** tests/test_approvals_p3_r3.py:342 (`test_n2_sweep_applied_draft_is_silent`) and similar.
- **What happens:** wrapping a sweep or scheduler-path test in a web proof would hide a future owner-origin `execute` that production would refuse.
- **Fix:** scope the proof to the owner steps only (`with owner_scope(tb):`), not the whole test.

## Not checked
- How Gmail really stamps `Authentication-Results` on live mail (owner live check 1).
- The P3 test-name diff beyond the P4 files.
- The race between a chat `block` and a web `block` at the same moment: both are read-modify-write, so one change can be lost (owner-only, low impact).

---

# Round 2

Scope: the round 1 fixes in core/owner_mail.py, owner_commands.py, proof.py (`check_running`), executor.py, records.py, tools/mail_auth.py, monitor/views.py, and tests test_p4_r2.py, test_p4_wave3.py, test_approvals_p3_r3.py, test_outbox_p2_r3.py.
Lead's run: 2322 passed, 1 skipped, 1 xfail; official Trap Pack 20/20.

Result: **1 BLOCKING (new), 2 NIT (R2-N1 is round 1 N2, still open; R2-N2 is new).** Round 1 findings: 11 RESOLVED, 1 OPEN (N2, NIT).

## Round 1 findings

| # | Status | Note |
| --- | --- | --- |
| B1 | RESOLVED | test_p4_r2.py:30 covers 1 sent, 2 waiting, still claimed, and "continue" finishes. |
| N1 | RESOLVED | owner_mail.py maps `owner proof` stops to "your approval timed out; reply continue…". The test checks that the raw code and "self-check" are gone. |
| N2 | **OPEN** (NIT) | See R2-N1. Moving `accept` under `_LOCK` changes nothing, because the TTL is measured from `issued_at` (mint time), not from the time of accept. |
| N3 | RESOLVED | `check_running` applies only to `mailbox`, `sheets_row` and `docs_append`. The test at test_p4_r2.py:69 shows the records survive and no alert is sent. |
| N4 | RESOLVED | mail_auth.py: a dmarc pass counts only when `header.from` is aligned. Missing or misaligned falls through to the dkim/spf alignment check. |
| N5 | RESOLVED | Only the topmost header is read, and a non-Gmail one returns "none". |
| N6 | RESOLVED | The view is checked first (owner_commands.py:187), and the capture is lazy with trailing punctuation stripped. Tested. |
| N7 | RESOLVED | records.py:181 uses the blocked label. Tested. |
| N8 | RESOLVED for new sends, but it introduced R2-B1 for resumed runs. |
| N9 | RESOLVED for approval cards (the sender check is appended to `reason` and rendered as text). Activity rows still don't show it. Accepted, no action. |
| N10 | RESOLVED | test_p4_r2.py:223 and :238 cover these. test_p4_wave3.py:385 uses monkeypatch instead of reload. |
| N11 | RESOLVED | test_approvals_p3_r3.py:343 puts the owner proof around the owner step only. test_p4_r2.py:255 adds a guard test. |

## Regression checks asked for

- **(a) `check_running`: OK.**
  - It is reached only for `mailbox`, `sheets_row` and `docs_append` (executor.py:893). Customer sends, `blocklist_change`, `service_switch`, `set_pause` and `config_change` still go through `check`. The parametrised test at test_p4_r2.py:100 shows each of them refused after expiry.
  - The MAC and subject are still verified (`_verify(..., ignore_age=True)`). Negative skew is still refused.
  - The nonce must equal `_entered`. `_entered` is set only by `P.scope`, which is called only right after `P.accept` (owner_commands.py:56, app.py:52).
  - Remaining weakness (not a finding): `P.scope` is public. A future caller that scopes a proof without accepting it would pass `check_running`. A grep test that `P.scope(` appears only in those two places would lock this in.
- **(b) `_LOCK` across accept: OK.**
  - No deadlock. Core never calls `owner_commands.handle_owner_message`; its only callers are in app.py (the background task and `_decide_sync`), and neither holds `_LOCK`.
  - The `handle_owner_message` calls inside `_handle` are `onboarding.handle_owner_message`, a different function.
  - Lock order is always `_LOCK` then `_BATCH_LOCK` (an RLock, and `stop_batch` has a 30 s timeout). Nothing takes them in the reverse order.
  - The lock is plain, not re-entrant, and nothing re-enters it.
- **(c) All-blocked batch: OK.**
  - owner_mail.py:195 runs after the stale check and after `load_task_plan` (the hash check). It makes no tool call.
  - A pending card is claimed with `decide_approval_if_pending` (a lost race returns ALREADY), then `executed_hash` is set and the stop is audited.
  - A crash between the two writes leaves the batch "approved, no hash". That shows as "Partly sent", and the next tap closes it again. It heals itself and nothing is ever sent.
  - `executed_hash` keeps its meaning ("closed, no more sends"), the same as `_close_partial` and `stop_batch`.
  - Cosmetic: on a partly sent batch whose recipients have all since been blocked, the text "Nothing sent: all N blocked" ignores the ones sent earlier. Not worth a change.
- **(d) N5 is fail-safe: yes.** Every miss returns "none":
  - no header;
  - a non-Gmail header on top;
  - an unaligned dmarc pass.

  "none" means `unverified_sender`, which leads to ask_owner. "none" never makes `from_me` true.

  One live risk: if Gmail ever stamps above another hop, every email becomes "unverified" and needs the owner. That is safe, but it would hurt the demo. Owner live check 1 covers it.
- **(e) Alert once: partly.** `ctx.alert` goes through `owner_notify`, whose outbox key is `(input_id, sha(text))`. The same kind on the same input sends one alert, and retries and resumes replay it. The text contains `action.kind`, so a run that loses both `mailbox` and `sheets_row` sends 2 alerts (at most 3). This is acceptable (R2-N2). In practice `check_running` refuses only when there is no accepted scope, which no production path has.
- **(f) Weak N2 test: not acceptable as a regression test, but acceptable to ship if relabelled.**
  - test_p4_r2.py:54 ends 9 minutes after minting, which is inside the TTL, so it passes with or without the change.
  - No test can make it fail, because the change doesn't do what it claims (R2-N1).
  - Either fix N2 for real and push the test past 10 minutes, or rename the test (it only checks that a command queued behind the lock still runs) and record N2 as a known limit.

## BLOCKING

### R2-B1. The N8 blocked-sender check refuses a resumed booking silently: the calendar event is left with no confirmation and no alert
- **Where:** core/executor.py:943-946.
- **What's wrong:** the new check runs when `resumed` is true too. The failing case:
  1. A `book` row has `create_event` done and `send_confirmation` not started (a crash between steps).
  2. The owner then blocks that customer.
  3. The resumed run (pipeline `_resume` runs before the pipeline's blocked check, approvals.py:252 likewise) returns `refused` with no `ctx.alert` and no `resume_refused`.

  The calendar event stays. The customer gets no confirmation. The owner gets no alert naming the event (the email path only audits `outcome:failed`). The row stays in `unfinished_rows`, so it is refused again, silently, on every later resume. This is the checklist's half-send case. Before N8 the resume would have completed.
- **Fix:** handle a resumed run the way the self-check path above it already does:
  ```python
  if why := blocked_by(to, cfg):
      if resumed:
          hx.ctx.alert(f"I could not finish {kind} for {hx.ctx.who}: the address is now blocked. "
                       + (f"A calendar event exists (id {_own_event(row, action, tools) or 'unknown'}), no email was sent. Delete it if needed."
                          if kind in ("book", "reschedule") else "No email was sent."), "Needs your attention")
          return ActionOutcome(status="refused", reasons=[f"{why} (blocked sender)"], result={"resume_refused": True})
      return ActionOutcome(status="refused", reasons=[f"{why} (blocked sender)"])
  ```
  Add one test: crash after `create_event`, add the customer to the blocklist, resume. Check: no email is sent, exactly one alert containing the event id, and a second resume does nothing.

## NIT

### R2-N1. The N2 fix has no effect, and an expired command is now dropped with no reply
- **Where:** core/owner_commands.py:41-53 and core/proof.py:57,85.
- **What's wrong:** the age is computed from `proof.issued_at`, so queueing still uses up the TTL whether `accept` runs before or inside the lock. The code comment at :42 is false.
- **New side effect:** a command queued for more than 10 minutes (for example "pause" behind a long batch) is now refused at `accept`. That gives an audit row and no reply. Before, the executor refused it and the owner got "command failed". The owner now gets silence on a pause.
- **Fix (about 3 lines):**
  - `accept` stores `_accepted[nonce] = now + PROOF_TTL`.
  - `check` calls `_verify(..., ignore_age=True)` and relies on that accepted expiry (`exp >= now`).
  - The mint-age check stays in `accept`.
  - Then change the N2 test to wait 12 minutes. Alternatively, correct the comment, reply `OT.command_failed()` on an `owner_proof_expired` refusal, and record N2 as a known limit.

### R2-N2. "Alert once" is once per action kind, not once per run
- **Where:** core/executor.py:896.
- **What's wrong:** the alert text contains the kind, so one run can send up to 3 alerts.
- **Fix (optional):** drop `({action.kind})` from the text so all record-step refusals for one input dedupe to one alert.

## Not checked
- I did not rerun the suite. The lead's numbers are used.
- I did not check live Gmail header order (owner live check 1).

---

# Round 3 (targeted: R2-B1, R2-N1, R2-N2)

Lead's run: 2326 passed, 1 skipped, 1 xfail; official 20/20.

Result: **R2-B1, R2-N1 and R2-N2 RESOLVED. 1 new BLOCKING (R3-B1).**

| # | Status | Evidence |
| --- | --- | --- |
| R2-B1 | RESOLVED | executor.py:946-950: a resumed run sends one alert that names the event id and returns `resume_refused`, so the row is terminal (`unfinished_rows` skips it). Tested at test_p4_r2.py:292. |
| R2-N1 | RESOLVED | The TTL now runs from accept (`_expiry()` = accept time + 10 min). `check` uses the stored expiry. A proof older than `MAX_ISSUE_AGE` (30 min) is refused at accept with a "Command failed" reply. Forged and replayed proofs stay silent. Tested at :53, :65 and :75. |
| R2-N2 | RESOLVED | The kind is gone from the alert text (executor.py:896), so the `owner_notify` outbox key dedupes to one alert per input. Tested at :316. |

**Fallback in `check` (proof.py:107-108): it can never pass.** The only `return None` needs a stored nonce whose expiry is still in the future (`exp >= now`). Every other branch returns a refusal code: "expired" for a stored-but-past or a pruned old nonce, "not_accepted" otherwise. A forged proof fails the MAC check first. A proof that was never accepted has no stored nonce, so it can't pass.

## BLOCKING

### R3-B1. TTL-from-accept lets the same proof be accepted twice between 10 and 30 minutes
- **Where:** core/proof.py:75-86 (`accept`) and :70 (`_expiry`).
- **What's wrong:** a nonce is pruned once 10 minutes have passed since accept. But `accept` only rejects a proof on age after 30 minutes since minting. In the 20 minutes between those two points, the nonce is gone from the table and the proof is still young enough, so the same proof is accepted again with a new 10-minute run.
- **How I confirmed it:** in a scratch run I minted a proof, accepted it, moved the clock 11 minutes forward and called `accept` again. The output was `REPLAY ACCEPTED, check= None`.
- **Before this change** the prune time equalled the issue TTL, so a pruned nonce was always too old to accept again.
- **Exploitability:** low. The proof object never leaves the process, and `claim_message` dedupes by message id. But the plan says the nonce is consumed once, and you asked me to confirm the change opens no replay. It does.
- **Fix (about 2 lines):** keep a nonce in the table until the proof can no longer pass accept's age check:
  - store `(run_exp, keep_until)` with `keep_until = issued_at + MAX_ISSUE_AGE + _SKEW`;
  - prune on `keep_until`;
  - have `check` compare against `run_exp`.

  Add a test: accept, advance 11 minutes, accept again, and expect `ProofError("owner_proof_replayed")`.
- **Pre-existing, not new:** the cap of 10 000 nonces can still evict a live nonce. That is fine at this scale.

## Not checked
- I did not rerun the suite.

## R3-B1 recheck

Lead's run: 2328 passed, 1 skipped, 1 xfail; official 20/20.

**Status: RESOLVED. No new BLOCKING.**

### Repro rerun
I reran the scratch repro with the clock moved forward after the first accept. "Second accept" is the result of calling `accept` again with the same proof.

| Clock after the first accept | Second accept |
| --- | --- |
| 0, 9, 11, 29 and 30 min | `owner_proof_replayed` |
| 30.5, 31 and 60 min | `owner_proof_expired` |

I ran the same check on a proof minted 29 s in the future, which is inside `_SKEW`:

| Clock after the first accept | Second accept |
| --- | --- |
| 30 and 30.4 min | `owner_proof_replayed` |
| 30.5 and 31 min | `owner_proof_expired` |

No step between those times lets the same proof through twice.

### Why no window is left
- A nonce is kept until `issued_at + MAX_ISSUE_AGE + _SKEW` (proof.py:72).
- `accept` refuses a proof once `now - issued_at` is more than `MAX_ISSUE_AGE` (proof.py:60).
- The nonce therefore stays stored 30 s longer than the proof can pass the age check, whatever the clock offset.
- A proof dated in the future is refused if it is more than `_SKEW` ahead. Otherwise its later `issued_at` also pushes `keep_until` later, so skew can't open a gap either.
- `check` reads `run_exp` (accept time + 10 min) and only ever passes while that expiry is still in the future.

### Limits that are not findings
- The 10 000-entry cap could still evict a live nonce. That would need 10 000 accepts within 30 minutes, which is not realistic here.
- A restart changes `_KEY`, so every old MAC fails.
