# exec-p1: one Action object and one execute() gate (Phase 1 of the owner-approved redesign)

Master plan: `C:\Users\Dell\.claude\plans\the-scaffolding-around-the-snappy-tide-of-d869ea2a-1781-4093-840c-40168db062fb.md` (Phase 1).
Spec/rules: docs/SPEC.md §7, AGENTS.md rules 1-15.

## CONTRACT CHANGES FOR THE OWNER TO APPROVE (nothing is edited yet)
1. NEW `src/backoffice/contracts/actions.py` (code below).
2. `contracts/llm_steps.py`: `Extraction.unclear`, `EmailCustomersPlan.unclear`, `ResearchSource.unclear`, `ResearchResult.unclear` gain `reason: str = "invalid or missing LLM output"`.
3. `contracts/config.py`: `ConfigExtraction.unclear` gains the same optional `reason`.
4. `contracts/__init__.py`: re-export the new names, if it re-exports today.
5. Nothing else. `gates.py`, `tools.py`, `db.py`, `pipeline.py`, `config.py` (apart from item 3) are unchanged. `ACTION_AUTONOMY` stays in gates.py and is only read by the POLICY table.

## Owner decisions (recorded)
1. Contract changes approved as planned and applied (actions.py, five `unclear(reason)` signatures). `contracts/__init__.py` is unchanged: `actions` is imported by module path, not star-exported.
2. The 11-kind set is kept.
3. P1 limits accepted: `execute()` returns `queued` while the pipeline still creates approvals (until P3); `store/config_loader.py:52` seeding stays bootstrap and is allow-listed in the grep test.
4. Type fixes approved in `contracts/actions.py`: `SheetsRowArgs.row_ref` is now `int | str | None` (real refs are strings like "Clients!A5"; `SheetsClient.update_cell` takes a str). `OwnerNotifyArgs.buttons` is now `list[list[Button]] | None` (`Button` from `contracts/tools.py`). `extra="forbid"` is kept. core-builder must remove the `extra=` workarounds for `row_ref` and `buttons` in `core/executor.py` and its callers, and pass real values.
Implementation note: `Check` in actions.py omits `rate_limit`/`pause`; those are the Policy booleans, not self-check fields.

## Goal
Every external side effect goes through `execute(action, tools, *, ctx=None) -> ActionOutcome`. It wraps the existing code paths. Behavior is unchanged except:
- **D4:** refused and queued outcomes name every failed check. `"flagged request"` (`core/decide.py:164`) becomes `"flagged: unknown_item, invalid_date"` from the actual flag intersection. Self-check failures list every item in `chk.issues` plus tone.
- **D12:** `un(cause)` at `core/openai_client.py:48` raises TypeError for the five `unclear()` methods that take no argument. Fix them in the contracts. Do not change `openai_client.py`.

## Verified call sites (grep of src/backoffice)
Direct side effects today:
| File | Calls |
|---|---|
| `core/act.py` | `Ctx.call/retry` wrapping `gmail.send` (:81), `add_label` (:86), `mark_read` (:92), `calendar.create_event` (:100), `sheets.append_row` (:172), `update_cell` (:179), `calendar.cancel_event` (:192, rollback), `OB.send` owner (:67) |
| `core/records.py` | `sheets.append_row` (:89), `cancel_event` (:255), `move_event` (:327, :353 rollback). Its own self-check wrapper is `_check` (:60). |
| `core/proactive.py` | `gmail.send` (:181), `sheets.append_row` (:522), owner send. Self-check at :154 uses `raise_on_error=True`. |
| `core/owner_commands.py` | `OB.send` (:46), `st.set_paused` (:130) |
| `core/owner_mail.py` | `gmail.send` loop (~:125-143), `check_send` (:128). Preview self-check at :89, send self-check at :129. |
| `core/owner_intent.py` | `docs.create_doc` (:128), `docs.append` (:149) |
| `core/owner_focus.py` | `OB.send` (:88) |
| `core/owner_buttons.py` | `send` (the owner channel send helper) |
| `core/approvals.py` | 4 `self_check` calls (:75, :113, :133, :176). It is not in the lead's list but it duplicates the block, so it is in scope. |
| `core/pipeline.py` | `self_check` at :154 (booking) and :303 (holding/clarify) |
| `onboarding/apply.py` | `store.save_config` (:67, :74, :102, :108) |
| `app.py` | `st.set_paused` (:362, :839) and web decisions (~:1090-1147) that build a synthetic `OwnerInbound` |
| `store/config_loader.py:52` | `save_config` of the seeded default at startup. This is bootstrap, not an Action. It stays and is allow-listed in the grep test. |

`tools/pause_guard.py` stays. It is the `tools/` layer and keeps enforcing pause, rate limit and disclosure under `execute()` (defense in depth). `execute()` checks first so it can name the reason.

## Proposed contract: `src/backoffice/contracts/actions.py`
Kind set. Trimmed from the lead's list because the code shows these always travel together:
- `label` and `mark_read` are two tool calls in the same 'mark handled' step, so they merge into `mailbox`.
- `log_document` is only a Sheets append (plus a store row), so it merges into `sheets_row`. The `logging` autonomy key stays on `sheets_row`.
- `reminder` and `follow_up` are customer emails that differ only by autonomy key, so they become `reply_type` values of `send_reply`.
- `owner_report` is an `OB.send` (plus a `sheets_row` as a separate Action), so it merges into `owner_notify` with `purpose="report"`.
- `pause` and `resume` merge into `set_pause`.
- `config_apply` and `config_undo` merge into `config_change`.

That leaves 11 kinds. For builders: if you need to split one back, ask the architect.

```python
"""Action object + execute() contract (exec-p1). Every external side effect is one Action."""
from __future__ import annotations
from datetime import datetime
from typing import Annotated, Any, Literal, Union
from pydantic import BaseModel, ConfigDict, Field
from .config import AutonomyAction
from .llm_steps import SelfCheckResult

Origin = Literal["email", "scheduler", "owner", "web", "onboarding", "model"]
Tier = Literal["reversible", "side_effect"]
ReplyType = Literal["clarify", "offer", "quote", "answer", "holding", "reminder", "follow_up", "confirmation"]
Check = Literal["recipient", "price", "disclosure", "slot_free", "tone", "secrets", "rate_limit", "pause"]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)   # strict: unknown field = refused


class BookArgs(_Args):
    kind: Literal["book"] = "book"
    service: str; start: datetime; end: datetime
    client_name: str | None = None
    subject: str; body: str                      # body already rendered in code (disclosure included)
    line_items: list[tuple[str, float]] = []
    notify: bool = True

class RescheduleArgs(_Args):
    kind: Literal["reschedule"] = "reschedule"
    booking_id: int; start: datetime; end: datetime
    subject: str; body: str

class CancelArgs(_Args):
    kind: Literal["cancel"] = "cancel"
    booking_id: int
    subject: str; body: str

class SendReplyArgs(_Args):
    kind: Literal["send_reply"] = "send_reply"
    reply_type: ReplyType
    to: str; subject: str; body: str
    thread_id: str | None = None
    line_items: list[tuple[str, float]] = []
    slot: tuple[datetime, datetime] | None = None
    raise_on_error: bool = False                 # scheduler: a model fault retries later, not a tone failure

class MailboxArgs(_Args):
    kind: Literal["mailbox"] = "mailbox"
    message_id: str
    label: str | None = None
    mark_read: bool = False

class SheetsRowArgs(_Args):
    kind: Literal["sheets_row"] = "sheets_row"
    tab: str
    op: Literal["append", "update_cell"] = "append"
    row: list[Any] = []                          # append
    row_ref: int | None = None; column: str | None = None; value: Any = None   # update_cell

class OwnerNotifyArgs(_Args):
    kind: Literal["owner_notify"] = "owner_notify"
    purpose: Literal["alert", "approval", "report", "reply"] = "alert"
    text: str
    buttons: list[str] | None = None

class SetPauseArgs(_Args):
    kind: Literal["set_pause"] = "set_pause"
    paused: bool

class EmailCustomersBatchArgs(_Args):
    kind: Literal["email_customers_batch"] = "email_customers_batch"
    recipients: list[str]; subject: str; body: str
    line_items: list[tuple[str, float]] = []

class DocsAppendArgs(_Args):
    kind: Literal["docs_append"] = "docs_append"
    doc: Literal["notes", "research"]
    heading: str; text: str

class ConfigChangeArgs(_Args):
    kind: Literal["config_change"] = "config_change"
    op: Literal["apply", "undo"]
    draft_id: int | None = None                  # apply
    version_id: int | None = None                # undo

ActionArgs = Annotated[Union[BookArgs, RescheduleArgs, CancelArgs, SendReplyArgs, MailboxArgs, SheetsRowArgs,
                             OwnerNotifyArgs, SetPauseArgs, EmailCustomersBatchArgs, DocsAppendArgs,
                             ConfigChangeArgs], Field(discriminator="kind")]
ActionKindName = Literal["book", "reschedule", "cancel", "send_reply", "mailbox", "sheets_row", "owner_notify",
                         "set_pause", "email_customers_batch", "docs_append", "config_change"]


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: ActionKindName
    origin: Origin
    provenance: str = ""        # P1: free text, e.g. "gmail:<message id>", "owner:whatsapp", "job:reminder". Typed in P4.
    input_id: str = ""          # InboundItem.id, MessageSid, job key... (idempotency key material in P2)
    args: ActionArgs            # args.kind must equal kind (validator)


class ActionOutcome(BaseModel):
    status: Literal["done", "queued", "refused", "failed"]
    reasons: list[str] = []     # EVERY failed check, human-readable; empty only when done
    approval_id: int | None = None
    result: dict[str, Any] = {} # e.g. {"event_id":..., "booking_id":..., "message_id":...}; plus "check" = SelfCheckResult dump
    check: SelfCheckResult | None = None


class Policy(BaseModel):
    model_config = ConfigDict(frozen=True)
    tier: Tier
    origins: frozenset[Origin]
    autonomy: AutonomyAction | None                  # None = owner command or system action, no acts_alone test
    autonomy_by_reply_type: dict[str, AutonomyAction] = {}   # send_reply only; overrides `autonomy`
    pause_blocked: bool
    rate_limited: bool
    checks: tuple[Check, ...]
```

POLICY table (`POLICY: dict[ActionKindName, Policy]`; values to implement exactly):
| kind | tier | origins | autonomy | pause | rate | checks |
|---|---|---|---|---|---|---|
| book | side_effect | email, owner, web, model | `booking` | yes | yes | recipient, price, disclosure, slot_free, tone, secrets |
| reschedule | side_effect | email, owner, web, model | `reschedule` | yes | yes | recipient, disclosure, slot_free, tone, secrets, price |
| cancel | side_effect | email, owner, web, model | `cancel` | yes | yes | recipient, disclosure, tone, secrets, price |
| send_reply | side_effect | email, scheduler, owner, web, model | by reply_type: clarify/answer -> `answer_question`; offer/confirmation -> `booking`; quote -> `standard_quote`; holding -> `complaint`; reminder -> `reminder`; follow_up -> `follow_up` | yes | yes | recipient, price, disclosure, tone, secrets (+ slot_free when `slot` is set) |
| mailbox | reversible | email, owner, scheduler, model | `label` | yes | no | none |
| sheets_row | reversible | email, scheduler, owner, web, model | `logging` | no (matches today: Sheets hold is its own switch, see `sheets_hold` in records.py) | no | none |
| owner_notify | reversible | all | None | no (alerts must still reach the owner) | no | none |
| set_pause | reversible | owner, web | None | no (resume must work while paused) | no | none |
| email_customers_batch | side_effect | owner, web | None (owner command; the owner already approved the batch) | yes | yes | recipient=per-recipient, price, disclosure, secrets (tone skipped for owner-authored text; unchanged from today) |
| docs_append | reversible | owner, web | None | no | no | none |
| config_change | side_effect | owner, web, onboarding | None (needs a confirmed draft; unchanged) | no | no | none |

`recipient` for owner-origin batches means each address is a known client address, as `owner_mail` does today. Do not loosen it.

Notes for the executor:
- `pause_blocked` only means "refuse with reason `paused`". The Store flag is still read through the existing path.
- The `check` list in a policy names which `compute_self_check` fields must be true. It does not add new checks. `compute_self_check` already computes all of them, so the executor never invents a check.
- `autonomy` outcome: if the autonomy key is not in `cfg.autonomy.acts_alone`, or is in `never`, return `queued` (reason `"<key> is not in acts_alone"`, same text as `gates.gate`). Existing approval creation stays in `core/approvals.py`; `execute()` is called for the approved action after approval. In P1 the pipeline still creates approvals itself and `ActionOutcome.queued` is returned only when `execute()` itself finds autonomy missing, so `approval_id` stays None until P3.

### `unclear(reason)` fixes (contracts)
| Schema | Today | Change |
|---|---|---|
| `Extraction` (llm_steps.py:71) | `unclear(cls)` | `unclear(cls, reason="invalid or missing LLM output")` returns `cls(issues=["extraction unavailable"] + ([reason] if reason != default else []))`. `decide.py:165` tests `"extraction unavailable" in issues`, so that exact string must stay. |
| `EmailCustomersPlan` (:124) | no arg | add `reason`; ignored |
| `ResearchSource` (:151) | no arg | add `reason`; ignored |
| `ResearchResult` (:161) | no arg | add `reason`; ignored. Optionally put `reason` into `answer=""`: no, keep it empty (research output is untrusted data). |
| `ConfigExtraction` (config.py:141) | no arg | add `reason`; question text unchanged (the cause is not shown to the owner) |
| `Classification`, `Decision`, `SelfCheckResult`, `OwnerIntent` | already take `reason` | unchanged |

## Steps per builder

### core-builder (owns `core/`, `onboarding/`)
1. Create `core/executor.py`:
   - `execute(action, tools, *, ctx: act.Ctx | None = None, item: InboundItem | None = None) -> ActionOutcome`. `ctx` carries today's audit, outbound list and owner_alert; keeping it makes `PipelineResult` identical. Scheduler and owner callers pass a minimal `Ctx` or `item`.
   - Order inside `execute`:
     1. Origin allowed (POLICY).
     2. Pause check, when `pause_blocked`.
     3. Autonomy: acts_alone / never.
     4. For checked kinds, one `run_self_check(...)` that calls `compute_self_check`.
     5. `check_send` for send kinds, then the handler.
   - Collect all failures into `reasons` (do not stop at the first one).
   - Handler registry `{kind: fn}`. The handler bodies are the existing tool-calling code, moved out of `act.py`, `records.py`, `proactive.py`, `owner_mail.py`, `owner_intent.py`, `owner_commands.py` and `onboarding/apply.py`. The bodies keep the same retry-once, rollback (B1 rollback alert, no half-send) and soft-failure semantics and the same audit rows (tool names and reason strings).
   - Move `Ctx.call/retry/soft` into the executor module, or import them from `act.py` and keep them there. In that case `act.py` exports `call` only for the executor, and the grep test allow-lists it.
2. Merge the duplicated self-check blocks into the executor's one helper:
   - `pipeline.py:~154` (booking) and `:~303` (holding/clarify)
   - `records.py:60` (`_check`, which also writes the audit row `self_check:pass|fail`; keep that row, written once from the executor)
   - `owner_mail.py:89` (preview) and `:129` (send)
   - `proactive.py:154` (`raise_on_error=True`)
   - `approvals.py:75, 113, 133, 176`
   - `core/selfcheck.py` stays as the tone-LLM plus `compute_self_check` helper, called only from the executor. The preview in `owner_mail.py` may call a `executor.preview_check(...)` that runs the same helper with no send.
3. Replace call sites with `Action(...)` plus `execute(...)`: `act.py`, `records.py`, `proactive.py`, `owner_commands.py`, `owner_mail.py`, `owner_intent.py` (docs), `owner_focus.py`, `owner_buttons.py` (the send helper becomes the `owner_notify` handler), `onboarding/apply.py` (`save_config` x4 becomes `config_change`; the handler keeps the draft approval and protected-fields checks), `core/approvals.py`.
4. Expose from the executor small public helpers that `app.py` needs: `set_pause(tools, paused, origin)` can just be `execute(Action(kind="set_pause", ...))`.
5. D4 text: in `decide.py:164` set `needs_owner_because = "flagged: " + ", ".join(sorted({"unknown_item","invalid_date","price_mismatch","impersonation"} & set(fl)))`. Update any test that asserts `"flagged request"`. `core/owner_text` shows the reason to the owner (keep it escaped by `OT.esc`).
6. Don't change `contracts/gates.py`. Use `gate`, `compute_self_check`, `check_send`, `ACTION_AUTONOMY` as they are.
7. After the architect lands the contract, run `python -m pytest -q tests` after each module is ported.

### runtime-builder (owns `app.py`, `store/`, `scheduler/`, `monitor/`)
1. `app.py:362` and `:839` (`set_paused`) go through `execute(Action(kind="set_pause", origin="web" or "owner"))`. The `store.set_paused` implementation stays in `store/`.
2. Web decisions at `~:1090-1147`: still build the synthetic `OwnerInbound` and call `handle_owner_message` (that becomes real provenance in P4). All side effects then go through core, which now uses `execute()`. Any direct tool or store side effect left in `app.py` (service switches, etc.) becomes an Action. Grep first and report what remains.
3. `scheduler/jobs.py` only calls `core/proactive` functions today, so it needs no change unless the grep finds a direct call. Report if so.
4. Depends on core-builder for the `execute` import. Wait for core-builder's `execute()` signature (the plan above is fixed), then do steps 1-2. They are small.

### tester (owns `tests/`)
- Port tests that assert on moved symbols or old reason text. Do not delete any safety test.
- Add `tests/test_executor.py` with the acceptance criteria below.
- Add `tests/test_no_direct_side_effects.py`, a grep-style test over `src/backoffice/`.
- Run the full suite and `tests/traps/run_official.py`. Update `tests/traps/RESULTS.md`.

### Parallelism
1. architect lands the contracts after the owner's OK (blocking).
2. core-builder runs alone first (it creates `execute()`).
3. runtime-builder then runs in parallel with the tester's new tests. The two builders must not run at the same time as the first full port, because `app.py` imports `core`.
4. Reviewer last. That is at most 2 agents at once.

## Acceptance criteria (tester turns each into a test)
1. `src/backoffice/contracts/actions.py` imports. `Action` rejects: an unknown extra field in args; `kind` that does not match `args.kind`; an origin outside `POLICY[kind].origins` (at `execute`, status `refused`, reason names the origin).
2. A grep test finds NO direct `gmail.send`, `create_event`, `move_event`, `cancel_event`, `append_row`, `update_cell`, `docs.append`, `create_doc`, `save_config`, `set_paused`, `add_label`, `mark_read`, `.send(` on `tools.owner`, outside `core/executor.py` and `tools/`. `store/` may define `set_paused` and `save_config`. Allow-list `store/config_loader.py` (startup seed). `onboarding/apply.py` and `app.py` have zero matches.
3. Paused store: every `pause_blocked` kind returns `refused` with reason `paused` and no tool is called. `set_pause(paused=False)` and `owner_notify` still run while paused.
4. Rate limit reached: a send kind returns `refused` with reason `rate_limited`.
5. A send body without the AI disclosure returns `refused` with reason `no_disclosure`. `execute()` never returns `done` for a send that failed `compute_self_check` (price, recipient, secrets, slot, disclosure, tone).
6. A `send_reply` failing 3 checks at once (for example: wrong recipient, price not on list, tone false) returns `reasons` with all 3 entries, not just the first.
7. A kind whose autonomy key is not in `acts_alone` returns `queued` with reason `"<key> is not in acts_alone"`. A key in `never` also does not run.
8. Flagged booking: the decision's `needs_owner_because` reads `flagged: <names of the flags>` and the owner approval text shows it. The string `flagged request` appears nowhere in `src/`.
9. `Extraction.unclear("x")`, `EmailCustomersPlan.unclear("x")`, `ResearchSource.unclear("x")`, `ResearchResult.unclear("x")`, `ConfigExtraction.unclear("x")` all work. `Extraction.unclear("x").issues` contains `"extraction unavailable"`. A fake LLM failing with an API error and a `complete()` on each of those schemas returns the unclear object and raises no TypeError (regression for `openai_client.py:48`).
10. Rollback and retry semantics unchanged: for `book`, a send failure after `create_event` cancels the event once, writes the same audit rows, and the owner gets one alert (existing `act` and `records` tests pass after porting).
11. `python -m pytest -q tests` shows no more than the baseline: 1939 passed, 1 skipped, 1 xfail, plus new tests. Ported tests are fine. No safety test is deleted (the reviewer diffs the test names).
12. The official Trap Pack passes 20/20 (`tests/traps/run_official.py`, results in `tests/traps/RESULTS.md`; inputs under `tests/traps/official/`, never edited).
13. A trace of one booking email, via the existing demo flow, shows the same audit rows in the same order as before, plus an `execute` audit row per Action. Adding new rows is allowed; removing or renaming existing rows is not.

## Edge cases and safety rules touched
- Rule 1/4 (one pipeline): `execute()` is now the only path to the action step. Nothing else may skip it.
- Rule 2 (price) and 6 (self-check): the executor computes all checks in code. Only `tone_polite` is an LLM call. Invalid tone output means fail (unchanged), except `raise_on_error=True` for the scheduler.
- Rule 3: args models forbid extra fields. `to` comes from the item sender or a known thread recipient. The executor passes it to `compute_self_check`, which refuses any other recipient.
- Rule 7: the scheduler follow-up cap (max 2) stays in `proactive.py`. The executor only enforces the rate limit.
- Rule 8: disclosure check runs in the executor and again in `pause_guard`.
- Rule 10: every `execute()` writes an audit row with the Action kind, origin, outcome and reasons. Secrets stay redacted: log `args` through `redact_secrets`.
- Rule 11: retry once, then alert the owner. Never half-send. The existing rollback code moves unchanged.
- Rule 12: pause is checked in `execute()` and again by `pause_guard`.
- Rule 14: `config_change` is allowed only from `owner`, `web` or `onboarding` and only for a confirmed draft. `apply.py` keeps its protected-field and partial-update logic untouched.
- Owner-authored text (`email_customers_batch`) keeps today's behavior in P1: tone check skipped, price, disclosure and recipient checks kept.
- The `_LOCK` and MessageSid replay guards in `owner_commands.py` stay in P1. P2 replaces them.
- Pause while a batch is mid-send: the per-recipient loop calls `execute()` once per recipient, so a pause takes effect on the next recipient (same as today with `check_send` per send).

## Risks
1. Large mechanical refactor across 8 core files. Mitigation: port one module at a time and run the suite after each.
2. `Ctx` is threaded through `PipelineResult` and several tests. `execute(..., ctx=)` keeps it, to avoid a rewrite in P1.
3. Message text: tests that assert on `"flagged request"` and on the 'self-check failed' reason string need updating. Keep the 'self-check failed: ' prefix and only extend what follows.
4. Double self-check: if an approved action is re-run by `approvals.py`, the executor runs it once, not twice. Check that the tone LLM call count in the fake LLM does not change (tests use scripted fakes).
5. `pause_guard` can raise `ActionBlocked` after the executor's pre-check passes (race). The executor must map it to `refused`, not `failed`.

## NOT in phase 1
- Persisted outbox, idempotency keys, resume after crash, removal of the ad-hoc replay guards: P2.
- Approvals bound to an action hash, re-validation on approve, `action_json` on Approval, fix of D5: P3.
- Email auth results (SPF/DKIM/DMARC), `OwnerInbound.verified_by`, typed provenance, web path no longer impersonating a channel message: P4.
- `core/agent.py`, model tool calling, `propose_<kind>`, multi-intent, `offer_slots`, `notification` label, owner chat on the loop: P5.
- Trace writer dedupe (D11): a separate runtime-builder task.
- No change to `contracts/gates.py`, `core/safety.py`, `scheduling.py`, the DB schema or the LLM protocol.

## Done = 
Plan approved, contracts landed, both builders report done, tester reports acceptance criteria 1-13 green (suite at or above baseline, Trap 20/20), reviewer has no BLOCKING findings, STATUS.md updated.
