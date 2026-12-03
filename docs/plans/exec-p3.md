# exec-p3: approvals bound to the exact action and re-validated before they run (Phase 3 of the owner-approved redesign)

Master design (scope and owner decisions): `C:\Users\Dell\.claude\plans\the-scaffolding-around-the-snappy-tide-of-d869ea2a-1781-4093-840c-40168db062fb.md` (Phase 3).
Builds on: docs/plans/exec-p1.md, docs/plans/exec-p2.md, docs/reviews/exec-p2.md (deferred NIT 3, R3-N3, R3-N4, R3F-N1).
Rules: AGENTS.md 2, 5, 6, 11, 14 (and 1-15 unchanged), docs/SPEC.md section 7.

## CONTRACT CHANGES FOR THE OWNER TO APPROVE (nothing is edited yet)
1. `contracts/db.py`: `Approval` gains `action_json`, `action_hash`, `executed_hash`, `config_version`, `supersedes`; `decision` gains the value `superseded`; `Store` gains `decide_approval_if_pending`, `reopen_approval`, `outbox_for_input`.
2. `contracts/actions.py`: `RescheduleArgs` and `CancelArgs` gain `line_items`; new `ApprovedAction` and `OwnerTaskPlan` models (what `action_json` holds); new `canonical_json` / `bind` helpers (one canonicalisation for every hash).
3. `contracts/tools.py` and `contracts/gates.py`: `CalendarClient.is_free(start, end, ignore_event_id=None)` and `compute_self_check(..., own_event_id=None)`. Needed so a resumed row's own calendar event counts as "ours" (item 4). This touches `tools/calendar.py` (integrations-builder, small). See OPEN 1.
4. Nothing else. `llm_steps.py`, `config.py`, `pipeline.py` unchanged. Every new field and parameter has a default, so existing rows, constructors and fakes load unchanged.

## Owner decisions (recorded, from the master design)
- (a) An Edit sends in one step after the checks, with no preview.
- (b) Price changed before "yes": nothing is sent; the old approval is `superseded`; a fresh approval card shows the updated action. Slot taken before "yes": nothing is booked; today's `_reoffer` offers the customer new times.
- (c) `set_executed_hash(approval_id, executed_hash)` is added to the Store Protocol.
- (d) A booking held because the calendar was off: after the calendar is switched back on, the first Approve builds the exact slot and issues a fresh card. The old card is superseded, and the owner approves the new card to book.
- (e) N3: ApprovedAction carries requested_start/requested_end/booking_id.

- APPROVED by the owner (all five OPEN questions): contracts as planned; authority via `Ctx.verdict` / `Ctx.approval_id` with the executor re-testing `acts_alone`; `superseded` + `reopen_approval` instead of an `executing` state; `CalendarClient.is_free(..., ignore_event_id=None)` and `compute_self_check(..., own_event_id=None)` ADDED; legacy approvals use lazy re-bind (first tap runs nothing, fresh bound card, old card `superseded`); the slot is fixed when the card is created. Contracts applied.

## Goal
An approval is a hash-bound record of the exact action the owner was shown. "Yes" runs that stored action, after the executor re-checks it against the current state. Nothing is rebuilt from loose payload fields. The executor stops trusting caller-supplied self-checks and autonomy flags. Two simultaneous decisions cannot both run.

---

## 1. Proposed contract code

### 1.1 `contracts/db.py`
```python
ApprovalDecision = Literal["pending", "approved", "edited", "rejected", "superseded"]


class Approval(BaseModel):
    """A pending owner decision. Owner replies "<id> 1|2|3" (1 Approve, 2 Edit, 3 Reject)."""
    id: int | None = None
    kind: Literal["action", "config_draft", "owner_task"] = "action"
    action_proposed: str  # human-readable summary shown on WhatsApp (generated from action_json since exec-p3)
    payload: dict[str, Any] = {}  # DISPLAY / LEGACY ONLY since exec-p3: never executed from once action_hash is set
    reason: str
    input_id: str = ""
    whatsapp_message_id: str = ""
    decision: ApprovalDecision = "pending"
    created_at: datetime
    decided_at: datetime | None = None
    # exec-p3: the approval holds the exact thing the owner saw. All defaults, so old rows load ("" = legacy row).
    action_json: str = ""      # canonical JSON: kind=action -> ApprovedAction; config_draft -> ConfigDraft; owner_task -> OwnerTaskPlan
    action_hash: str = ""      # sha256 hex of action_json (see actions.bind)
    executed_hash: str = ""    # hash of what actually ran: == action_hash on Approve; the new action's hash on Edit
    config_version: int | None = None  # newest ConfigVersion.id when the action was rendered (prices came from it); audit + hint
    supersedes: int | None = None      # id of the approval this one replaces (price changed, legacy re-bind)
```
`Store` additions (SQLite implements; none touches existing methods):
```python
    def decide_approval_if_pending(self, approval_id: int, decision: str, at: datetime) -> bool:
        """Atomic compare-and-set: pending -> decision, True only for the single caller that changed it.
        Missing id, or an approval already decided -> False (never raises for 'already decided').
        SQLite: BEGIN IMMEDIATE under the store lock, read, test decision == 'pending', write, commit."""
        ...
    def reopen_approval(self, approval_id: int, from_decision: str) -> bool:
        """Atomic: from_decision -> pending, decided_at cleared. True only if the row was in from_decision.
        Used when a claimed approval's run is refused for a retryable reason (paused, rate limit, in progress):
        the owner can answer again, nothing is lost."""
        ...
    def outbox_for_input(self, input_id: str) -> list[OutboxEntry]:
        """All outbox rows of one input, oldest first. SQLite: WHERE input_id=? (index outbox_input). Fixes R3F-N1."""
        ...
```

Decision value `superseded` IS needed. Reasons: (1) the old approval must close so it can never be approved again, and it must not read `rejected` (the owner did not reject) or `approved`/`edited` (nothing ran); (2) `list_approvals("pending")` consumers (owner focus, monitor, onboarding `pending_draft`) must stop seeing it; (3) the audit and monitor need to show "replaced by #N". It is a widened `Literal`, so old rows load. Consumers that branch on decision text (grep `decision ==` in `app.py`, `monitor/views.py`, `onboarding/*`, `owner_focus.py`, `app.js`) must treat `superseded` as closed; runtime-builder checks `monitor/views.py` and `app.js` render it as a badge, not an error.

No `executing` state is added. The claim is the compare-and-set to the final value (`approved` / `edited`) before the run, and `reopen_approval` puts it back on a retryable refusal (section 2). See the crash-window mitigation there.

### 1.2 `contracts/actions.py`
```python
class RescheduleArgs(_Args):
    ...                                   # existing fields unchanged
    line_items: list[tuple[str, float]] = []   # NEW: the priced lines the body quotes; the executor re-checks them

class CancelArgs(_Args):
    ...
    line_items: list[tuple[str, float]] = []   # NEW


def canonical_json(model: BaseModel) -> str:
    """The one canonical form every approval hash uses: model_dump(mode='json'), sorted keys, no spaces."""
    return json.dumps(model.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), default=str)


def bind(model: BaseModel) -> tuple[str, str]:
    """(action_json, action_hash). The hash is sha256 of the exact stored string."""
    s = canonical_json(model)
    return s, hashlib.sha256(s.encode()).hexdigest()


class ApprovedAction(BaseModel):
    """What Approval.action_json holds for kind='action'. Everything Approve, Edit and the re-offer need, so no payload
    field is read at run time. `args=None` means Approve only marks handled (complaints, discounts, unknown items:
    nothing executable); Edit still sends the owner's text, but only to `reply_to`."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    proposed: str = ""                    # Decision.proposed, for audit and the card
    type: str = "unclear"                 # Classification.type, for the card
    args: ActionArgs | None = None        # the exact action Approve runs (BookArgs / RescheduleArgs / CancelArgs ...)
    reply_to: str = ""                    # header sender: the ONLY address an Edit may reach (rule 3)
    thread_id: str | None = None
    message_id: str = ""
    subject: str = ""                     # original subject (Edit / re-offer reply subject)
    client_name: str | None = None
    service: str | None = None            # for the re-offer when the slot is taken
    flags: list[str] = []
    picked_slot: bool = False
    holding_sent: bool = False
    holding_note: str = ""
    snippet: str = ""                     # redacted customer excerpt shown on the card


class OwnerTaskPlan(BaseModel):
    """Approval.action_json for kind='owner_task' ("tell my customers ..."): recipients, text and price lines the owner confirmed."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    recipients: list[str]
    service: str | None = None
    note: str
    subject: str
    body: str                             # the rendered email, disclosure included, exactly as previewed
    line_items: list[tuple[str, float]] = []
```
`ActionOutcome.approval_id`: comment changes from "None until P3" to "set when status == 'queued' (the approval the executor created)". Field and type unchanged. Nothing is removed from any contract. `Approval.payload` stays (display, monitor, legacy rows).

### 1.3 `contracts/tools.py` and `contracts/gates.py`
```python
class CalendarClient(Protocol):
    def is_free(self, start: datetime, end: datetime, ignore_event_id: str | None = None) -> bool: ...

def compute_self_check(..., own_event_id: str | None = None) -> SelfCheckResult:
    # slot: calendar.is_free(*slot) when own_event_id is None, else calendar.is_free(*slot, ignore_event_id=own_event_id)
```
The extra keyword is passed only when `own_event_id` is set, so existing fakes and test doubles with `is_free(s, e)` keep working.

### 1.4 How `config_draft` and `owner_task` approvals get hash-bound
| kind | `action_json` | built by | read by |
|---|---|---|---|
| action | `ApprovedAction` (args = the rendered Action args) | `core/approvals.create` (called by the executor queue path and `act_ask_owner`) | `core/approvals.load_bound` |
| config_draft | `ConfigDraft` JSON (without `id`) | `onboarding/draft.build_approval` via `actions.bind` | `onboarding/draft.draft_from` (verifies the hash, then parses `action_json`, not `payload["draft"]`) |
| owner_task | `OwnerTaskPlan` (body rendered at plan time) | `owner_mail.propose` | `owner_mail.execute` |

`draft_from` raising on a hash mismatch makes `executor._h_config` fail `refused: approval tampered` (first run), with an owner alert. `payload` keeps `draft`, `rounds`, `origin`, `staged_hash` for display and the web staging logic. A draft correction is already a NEW approval (insert-first in `service.py` / `web.py`), so each revision has its own hash; builder confirms with a grep that no code assigns into `payload[...]` of a stored approval after insert. Config-draft `config_version` is audit only: `apply_draft` merges onto the current config, so a newer live config does not block an apply (rule 14: a partial update never wipes existing services).

`owner_mail.execute` re-renders from live config today (rule 2). In P3 it compares the re-rendered body and line_items with `OwnerTaskPlan`. A difference (price, signature) means the owner confirmed older text: nothing is sent, the task is `superseded`, a new `owner_task` with the new preview is created and shown (the same rule as owner decision b).

---

## 2. The approval flow (core-builder)

### 2.1 Queue: the executor creates the approval
`execute()` gets two optional keyword inputs: `ask: AskInfo | None` (a core dataclass: summary, reason, type, snippet, flags, holding note, picked_slot, message_id, subject, client_name, service) and nothing else new. When autonomy is missing it no longer only marks the outbox row `queued`:
1. Build `ApprovedAction(args=action.args, reply_to=<recipient>, ...)` from `ask` (or minimal fields derived from the action when `ask` is None). `reply_to` is the header sender for email origin.
2. `actions.bind` -> `action_json`, `action_hash`. `config_version` = newest `ConfigVersion.id` (None when there is none).
3. `store.add_approval(...)`; the new id goes into the outbox row (`result["approval_id"]`) and into `ActionOutcome.approval_id`; status stays `queued`. Audit `execute:<kind>:queued` includes the approval id and the first 12 hex of the hash.
4. The owner card is generated by `approvals.card_text(tools, approval)` from the stored `ApprovedAction` only (never from `payload`), sent via `owner_notify`.
5. Replays: a `queued` outbox row that already has an `approval_id` returns that id; no second approval (key = same input).

`act.act_ask_owner` builds the Action (for `confirm_booking` with a known service and no `unknown_item` / `invalid_date` flag: `render_booking_email` + `choose_slot` at queue time, filling `BookArgs`; for a picked-slot `reschedule`: `RescheduleArgs`) and calls `X.execute(..., ask=AskInfo(...))`. Proposals with nothing executable (complaint, refund, discount, unknown item, quote and the rest of today's "other types") call `approvals.create(...)` directly with `args=None`. `act_ask_owner` stops writing `payload` by hand; `payload` is filled by `approvals.create` as a display copy.

Behaviour note (decided here, see OPEN 4): the slot is chosen when the card is created, not when "yes" arrives. A day-only request no longer picks "the first free slot of the day at approve time". If that slot is taken by "yes", `_reoffer` offers new times (owner decision b). If no slot is free at queue time the approval is created with `args=None` and the card says it needs the owner.

### 2.2 Run: `execute_approved(approval_id, tools, *, edit_text=None) -> ActResult`
New in `core/approvals.py`; `execute_approval`, `owner_commands.decide` (choices 1 and 2), `owner_mail.execute` become thin wrappers. It keeps returning `ActResult` so owner_commands and the web path keep their shape. Outcomes: `acted`, `clarified` (slot taken, new times offered), `asked_owner` with `approval_id=<new id>` (price changed, superseded, fresh card), `paused`, `failed`.

Steps, in this order:
1. Load the approval. Stale-account check (existing `is_stale`) stays first: refuse before any tool call.
2. `load_bound(approval)`: recompute `sha256(action_json)`; mismatch with `action_hash` raises `Tampered`. Refuse, audit `approval_tampered`, ONE owner alert, no tool call. A legacy row (`action_hash == ""`) goes to section 3 (migration).
3. Unfinished resume: `store.outbox_for_input(f"approval:{id}")`. If a row exists with a done step, resume it (no new decision, no edit). This replaces `resume_unfinished` use here and keeps the R2-B1 / R2-N3 messages. The approval may already read `approved` after a crash: an unfinished outbox row proves the claim was ours, so resume is allowed; otherwise a decided approval returns "already decided".
4. Price staleness (before the claim). Take the price lines from `args.line_items` (book / reschedule / cancel) or `OwnerTaskPlan.line_items`, and compare with the live config (`cfg.find_service(name).price`). `config_version` differing from the newest version is only a hint that triggers this comparison first; the line-item prices are authoritative. If any line differs or the service is gone:
   - re-render the action from the stored fields (service, start/end, client name) with the live prices; if the service is gone or no longer renders, close the approval as `superseded` with no successor and tell the owner ("service X is no longer on your price list");
   - otherwise: insert the successor approval first (`supersedes=<old id>`, new `action_json`/hash, not yet announced), then `decide_approval_if_pending(old, "superseded", now)`. CAS lost -> mark the new row `superseded` too and answer "already decided". CAS won -> announce the new card with a line saying what changed ("price for Haircut: 5,000 -> 6,000"). Nothing is sent to the customer. Return `ActResult(outcome="asked_owner", approval_id=new)`.
   - A crash after the insert and before the announce leaves a pending, unannounced approval; the monitor lists it. Accepted.
5. Claim: `decide_approval_if_pending(id, "edited" if edit_text is not None else "approved", now)`. `False` -> "Already decided." (two "yes" at once, or chat and web, produce exactly one run). The claim writes `executed_hash` only after step 6 below.
6. Build the action to run:
   - Approve: `ApprovedAction.args` exactly as stored. `args is None` -> record "handled", nothing sent, done.
   - Edit (decision a): a NEW `send_reply` Action (`reply_type="answer"`, `to=reply_to`, `thread_id`, body from `render_owner_reply_email(cfg, edit_text)`, `line_items=[]`, `provenance=f"approval:{id}:edit"`). Its hash becomes `executed_hash`; the audit row `owner_edited:<id>` records old and new hash. It runs in one step through `execute()`, with the same checks. An off-list amount in the owner's text fails `price` with "amount in body not on price list: ..." and the owner is told which check refused it. `line_items=[]` means any currency amount in an Edit is refused unless it is a list price the owner typed with a matching line item, which P3 does not support (stated in the owner message: "prices are added by me from your list").
7. `X.execute(action, tools, ctx=Ctx(origin="owner", input_id=f"approval:{id}", approval_id=id), reason=...)`. The approval is the authority (section 4), so only `acts_alone` is waived. Everything else is recomputed against current state by the executor: recipient is the stored `reply_to` / header sender, price against the live config, disclosure, secrets, tone (cached), slot free, pause, rate limit.
8. Map the result:
   - `done` -> `executed_hash` saved; for `confirm_booking` the existing post-steps (label, mark read, quote won) run as today; outcome `acted`.
   - `refused` with `slot not free` (and recipient, price, disclosure, secrets ok): `_reoffer` exactly as today (the stored `service`, `client_name`, start from `args`, `subject`); approval stays claimed as `approved`; outcome `clarified`. Unchanged owner text.
   - `refused` with a price issue after the claim (config changed between steps 4 and 7): `reopen_approval(id, <claimed>)`, repeat step 4 once; a second price refusal is a plain refusal (reopen, owner told).
   - `refused`/`failed` for pause, rate limit, in-progress, calendar hold, failed self-check, send failure: `reopen_approval(id, <claimed>)` so the approval is pending again (today's behaviour: "nothing is lost"); the owner message names the check.
9. Crash window between the claim (step 5) and the outbox row (inside `execute`): `sweep_orphans` (or `execute_approved` on the owner's next tap) reopens any approval in `approved`/`edited` with `action_json` set, `decided_at` older than `OUTBOX_LEASE` and no outbox row for `approval:<id>`. A test covers it.

`execute_approved` is the only place that passes an approval id as authority. `reject` uses `decide_approval_if_pending(id, "rejected", now)`; `False` -> "Already decided." (this also closes the reject-vs-approve race). `owner_commands` stops calling `decide_approval` itself for kind=action and owner_task (the executor / approvals module records the decision, once).

### 2.3 Resume without `_PASSED` (item 4)
`_PASSED` and `check=_PASSED` in `resume_unfinished` are deleted. `resume_unfinished` returns the rows to run (rows that are `running` or have a done step, as today) and runs each stored Action through `execute()` with the original `Ctx`.

In `_body`, a row with done steps (`resumed`) still skips only the autonomy test (a row with steps could only exist after authority was granted; `queued` rows have no steps). It no longer skips the checks. It runs `compute_self_check` (no tone LLM call: the body is byte-identical to the one that passed tone before the first step; documented, and a body-hash cache hit would return the same value) from the STORED fields:
- `recipient`: `args.to` (stored) against the item sender or known thread recipients;
- `price`: `args.line_items` against the live config, and every amount in the body against the list;
- `disclosure` and `secrets`: stored body;
- `slot_free`: `own_event_id` = the row's done `create_event` step value (book) or `booking.calendar_event_id` when `move_event` is done (reschedule). That event counts as ours, not as a clash. A row with no done calendar step has no event of its own, so the plain check applies (and per R2-B2 such rows are decided afresh anyway).

A resumed row whose stored price no longer matches the list is refused: status `refused`, reasons name the check, no email sent, row `failed` (not stuck), the owner gets ONE alert: "I could not finish <kind> for <who>: <reasons>. A calendar event exists, no email was sent." (`pipeline._resume` and `approvals.execute_approved` raise it; the pipeline writes `outcome:failed`). No automatic rollback. Pause and rate limit are still re-checked by `_precheck`, unchanged.

## 3. Migration of existing pending approvals (recommendation)
Existing pending approvals have only the loose `payload` (`action_hash == ""`). Options: (A) re-derive once, or (B) refuse with an owner message.

Recommendation: a hybrid that never runs anything on the first tap: **lazy re-bind, never execute a legacy row**. On the first "1"/"2" for an approval with `action_hash == ""`:
1. Build the bound copy with the SAME code the queue path uses (`approvals.create` from the payload's sender, service, requested time and flags, rendered with the live prices and a fresh `choose_slot`; for config_draft rebuild through `build_approval`; for owner_task through `owner_mail.propose`'s plan builder).
2. Insert it (`supersedes=<old id>`), close the old one `superseded`, send a fresh card: "I upgraded my safety checks, so approval 14 was refreshed as 17. Please check it and answer 17."
3. The tap itself does nothing else. Option (B) alone (refuse and tell the owner to reject) makes the owner redo the work; option (A) alone (run on the first tap) re-derives from untrusted loose fields, which is exactly what P3 removes. The hybrid costs the owner one extra reply per old approval and no code beyond what the queue path already needs. If the payload cannot be re-bound (no sender, unknown service) the old approval closes `superseded` with no successor and the owner is told to reject or handle it by hand.
4. Reject on a legacy row still works directly (CAS to `rejected`; the existing picked-slot decline email path keeps reading `payload`, which stays available for legacy rows only).
No startup bulk job (no notification flood, no execution at boot). A test loads a pre-P3 approval row (no new fields) and asserts the refresh, no tool call on the first tap, and a normal run on the refreshed id.

## 4. Autonomy and the self-check without caller input (item 3)
Removed from `execute()`: the `check=` and `autonomy_decided=` parameters (and from `_fanout`, `_H`, `act._send`, `act_booking`, `act_clarify`, `act_holding_reply`, `records.*`, `approvals`, `pipeline`, `proactive`, `owner_mail`). `_check_args` already derives the check inputs from the args; `execute()` now ALWAYS computes `run_self_check` itself for kinds with checks. `SendReplyArgs.raise_on_error` already exists for the scheduler.

Autonomy can only come from two places, both data the executor verifies:
1. **Gate verdict.** `Ctx` gains `verdict: Decision | None` (set once by `pipeline._run` right after `gates.gate`, copied into the Ctx of `records` and `act`). The executor derives the autonomy key from its own `POLICY` (kind, reply_type) and accepts:
   - side-effect kinds (`book`, `reschedule`, `cancel`, `send_reply`): `verdict.action == "act"` AND `gates.ACTION_AUTONOMY[verdict.proposed]` equals the policy key AND the key is in `cfg.autonomy.acts_alone` and not in `never` (re-tested from live config, not trusted); or `reply_type == "holding"` with `verdict.action == "ask_owner"` and `verdict.proposed == "holding_reply"` (the fixed complaint/refund holding mail, which gate() always routes this way);
   - reversible kinds (`mailbox`, `sheets_row`): any verdict that came out of `gate()` (act or ask_owner), because labelling and logging follow a decision, as today;
   - no verdict and origin `scheduler`: the executor tests `acts_alone` for the policy key itself (reminder, follow_up); no caller input at all;
   - otherwise (no verdict, key set, origin email/owner-driven): `queued` + approval (section 2.1). It never silently runs.
2. **Approval id.** `Ctx` gains `approval_id: int | None`, set only by `execute_approved`. The executor loads that approval, requires its claimed decision (`approved` / `edited`) and `sha256(stored action_json) == action_hash`, and that the action it was asked to run is `ApprovedAction.args` (Approve) or the Edit action recorded by `execute_approved`. Then (and only then) `acts_alone` is waived. A grep test asserts `approval_id=` appears only in `approvals.py` and `executor.py`.

A caller-supplied `SelfCheckResult` no longer exists on any code path into `execute()`. For decision purposes (the pipeline demoting an act to ask_owner on a failed check; scheduler "blocked" alerts; `owner_mail.propose` preview) callers use `executor.preflight(item, tools, action) -> SelfCheckResult` (the same `run_self_check` + the `self_check:pass|fail` audit row). It is advisory only: `execute()` never receives it and recomputes.

**Tone cache.** `core/selfcheck.self_check` memoises the tone verdict by `sha256(body)` in a bounded in-process dict (256 entries, newest kept), storing only a real LLM answer (never the error fallback, so a transient fault is not cached as "not polite" and `raise_on_error` still raises). Soundness: the tone prompt sees only the body. Effect: the pipeline's `preflight`, `execute()`, the approval-time re-run and a resume each pay for one tone call per distinct body. No kv or DB state; after a restart the first use calls the LLM again (accepted). A test asserts one `llm.complete` call for preflight + execute of one body, and two calls for two different bodies.

Required ordering: removing `check=` makes the executor see empty `line_items` today (`BookArgs.line_items` is never filled; Reschedule/Cancel have none), which would refuse every priced email. So `act_booking`, `move_booking`, `records._cancel` and `approvals` MUST pass the `items` they render, and the executor change cannot land before those callers. This is NIT 3 and R3-N3, and it is why wave 2 is one core-builder pass.

## 5. Carry-overs
- **R3-N4 (runtime-builder, `scheduler/poll.py`).** `_done(rows, ...)` today treats "audit rows, no final, no outbox row" as done, so a crash in classify/decide drops the email. New rule per message, using `store.outbox_for_input(m.id)`:
  - final = any `outcome:*` (other than `outcome:paused`) or a row with decision `failed` (the pipeline error path already alerted the owner);
  - no final, audit rows exist, and NO outbox row for the input: not done. Re-run once: set kv `rerun_np:<id>` = "1" and call `process_input`. If kv is already set (the re-run also left no final and no outbox row): audit `outcome:failed` ("pipeline did not finish twice"), send ONE owner alert through `executor.notify_owner` ("I could not process the email <subject> (id <id>); it needs you."), and treat as done from then on.
  - Rows with outbox rows keep the P2 logic (unfinished / stuck / capped), but computed per message from `outbox_for_input` instead of one table scan (`_unfinished_inputs` is deleted).
- **Visible effect for the sweep alert (core-builder, `executor.sweep_orphans`).** New `_VISIBLE = _EXTERNAL | {"cancel_event", "move_event"}`, used ONLY for the "done step, next not started" alert test. `_EXTERNAL` stays as is (it drives the stuck rule), so `cancel_event` and `move_event` remain re-runnable (idempotent; the Phase 2 404/410 handling stays). The alert text is built from the done steps (R3F-B1 pattern); new branch: `cancel_event`/`move_event` done and no send done -> "the calendar was changed but <who> has not been emailed; I will finish on the next poll if the email is still unread, otherwise tell them yourself." Once only via `result.alerted`.
- **Per-input lookup (runtime + core).** `Store.outbox_for_input` replaces the four `outbox_list(status, 1000)` scans in `resume_unfinished` and the table scan in poll. `outbox_list` stays for the monitor and the sweep.

---

## 6. Steps, files and waves

### runtime-builder (owns `store/`, `scheduler/`, `monitor/`, `app.py`)
1. `store/sqlite.py`:
   - Approvals live in the `approvals` JSON `data` column, so the new `Approval` fields need NO schema change: old rows load via the defaults.
   - `decide_approval_if_pending` and `reopen_approval`: `with self._lock`, `BEGIN IMMEDIATE`, read, compare, `UPDATE`, commit; return the bool. The existing `decide_approval` stays for the legacy callers (the P3 core code no longer calls it for approval claims).
   - `outbox_for_input`: `SELECT ... WHERE input_id=? ORDER BY created_at` (index exists); reuse the existing row-to-`OutboxEntry` code.
2. `scheduler/poll.py`: R3-N4 and the per-message lookup exactly as in section 5. Delete `_unfinished_inputs`.
3. `monitor/views.py`, `monitor/web/app/app.js`: show `superseded` as a closed state with "replaced by #N" (`supersedes` links the new row); read card text from `action_proposed` (already display text). Nothing writes to approvals from here.
4. Report any other direct approval write found (`app.py` web decide goes through `owner_commands`; confirm).

### core-builder (owns `core/`, `onboarding/`): after the contracts and the store land
1. `core/executor.py`: remove `check` / `autonomy_decided` from `execute`, `_H`, `_body`, `_fanout`; authority from `ctx.verdict` / `ctx.approval_id` (section 4); queue path creates the approval and returns `approval_id`; `preflight`; resume checks and `own_event_id` (2.3); delete `_PASSED`; `resume_unfinished` via `outbox_for_input`; `_VISIBLE` in `sweep_orphans`; sweep reopen of decided approvals with no outbox row (2.2 step 9).
2. `core/approvals.py`: `create`, `load_bound`, `card_text`, `execute_approved`, legacy re-bind, thin `execute_approval` / `reject_approval`; delete the `_execute` re-derivation block (`choose_slot` / `render_booking_email` / `R.execute_reschedule` from payload). `_reoffer` is kept and fed from the stored action.
3. `core/act.py`: `act_ask_owner` builds Action + `AskInfo` and calls `execute` (or `approvals.create` for non-executable); drop `check=` from `_send`, `act_booking`, `act_clarify`, `act_holding_reply`; `act_booking` takes and stores `line_items`.
4. `core/records.py`: drop `check=` / `autonomy_decided=`; pass `items` into `RescheduleArgs` / `CancelArgs` / `BookArgs`; `move_booking`, `execute_reschedule` fed from `RescheduleArgs`.
5. `core/pipeline.py`: set `ctx.verdict` after `gate`; use `preflight` for the demote-to-ask_owner decision; `_resume` raises the refused-on-resume alert.
6. `core/owner_commands.py`: reject through the CAS; stop recording decisions for kind=action / owner_task itself; new `asked_owner` / superseded / already-decided / tampered / refreshed texts via `owner_text.py`.
7. `core/owner_mail.py`: bind `OwnerTaskPlan` in `propose`; `execute` through `execute_approved`; supersede on a re-render difference; keep the "N sent, M waiting" text.
8. `core/selfcheck.py`: tone cache. `core/proactive.py`: drop `check=` / `autonomy_decided=` (scheduler origin tests `acts_alone` itself).
9. `onboarding/draft.py`: `build_approval` binds the draft (`bind`), `draft_from` verifies and reads `action_json`. `onboarding/apply.py`, `service.py`, `web.py`: no logic change except the CAS where they close a draft (`decide_approval_if_pending`) if the builder finds a decide-then-act race; report it.
10. Do not edit `contracts/`, `store/`, `tools/`, `channels/`. If something is missing, stop and report.

### integrations-builder (owns `tools/`, `channels/`): small, in wave 2
`tools/calendar.py`: `is_free(start, end, ignore_event_id=None)`. With an id, use `events().list(timeMin, timeMax, singleEvents=True)` (buffer applied as in `_free`) and ignore that event id and cancelled events; without it keep the freebusy path unchanged. `tools/factory.py` and any wrapper (`pause_guard`) pass the keyword through.

### tester (owns `tests/`)
`tests/fakes.py`: the three new Store methods with the CAS semantics above; fake `is_free(..., ignore_event_id=None)` ignoring that event. New `tests/test_approvals_p3.py` for the criteria below. Port tests that pass `check=` / `autonomy_decided=` or assert on loose `payload` keys (scenario stays, mechanism changes; no safety assertion loosened; reviewer diffs test names). Update `tests/traps/RESULTS.md`.

### Waves (at most 2 at once)
0. architect applies the contracts after the owner's OK (blocking).
1. runtime-builder (store, poll, monitor) with tester (fakes, test skeleton against the contract).
2. core-builder with integrations-builder (calendar tweak is independent; core uses the fake). The big wave; one core pass, because the executor change and its callers must land together (section 4, ordering).
3. tester ports and finishes, then reviewer (max 2 rounds, then escalate).

---

## 7. Acceptance criteria (tester turns each into a test)
Contracts and store
1. New `Approval` fields default, a pre-P3 row (JSON without them) loads, `ApprovalDecision` accepts `superseded`; `ApprovedAction`, `OwnerTaskPlan`, `bind`, `RescheduleArgs.line_items`, `CancelArgs.line_items` import and validate; the same `bind` input always gives the same hash.
2. `decide_approval_if_pending`: pending -> True once; a second call and a missing id -> False. Two threads: exactly one True. `reopen_approval` restores `pending` and clears `decided_at` only from the named state. `outbox_for_input` returns only that input's rows, oldest first, for done, failed and running rows.
Approval binding and run (the design's Verification list)
3. A tampered `action_json` (hash mismatch) is refused: no tool call, `approval_tampered` audit row, exactly one owner alert.
4. Two "yes" at the same moment (chat and web, two threads) produce exactly one booking, one event and one email; the loser gets "already decided". A concurrent approve and reject: exactly one wins.
5. Price changed in config after queueing, then "yes": no email, no event; the old approval reads `superseded`; a new pending approval (`supersedes` = old id) shows the new price on its card and in its `action_json`; the owner message names the change; answering the new id books at the new price.
6. Slot taken after queueing, then "yes": nothing booked; the customer gets the `_reoffer` email with new times; the thread stores the offered slots; the approval closes as today.
7. An Edit sends exactly once after the checks (one `gmail.send`, `executed_hash` set, audit holds old and new hash). An Edit containing an off-list price (for example "5000 naira") is refused with a reason naming the price check, nothing is sent, and the approval stays pending.
8. A resumed outbox row whose stored price no longer matches the list is refused: no send, one owner alert, row `failed` (not stuck).
9. The owner card text is generated from the stored `action_json`: change `payload` after queueing and the card (re-rendered) does not change; change `action_json` and the hash check fails.
10. The executor creates the approval: a queued `execute()` returns `status="queued"` with `approval_id` set, one approval row exists, and a replay of the same input returns the same id (no second row).
11. Resume without `_PASSED`: `_PASSED` no longer exists in `src/`; a crash after `create_event`, then resume, runs the price, recipient and disclosure checks from the stored `line_items` and completes (one event, one confirmation); the slot check passes because our own event is ignored (`ignore_event_id` was passed); the same resume with a foreign event in the slot is refused.
Carry-overs
12. R3-N4: a crash (BaseException) in classify leaves audit rows and no outbox row; `poll_once` re-runs it once; if that also leaves no final, the next poll writes `outcome:failed`, sends ONE alert, and never touches it again. A pipeline error row (`failed`, already alerted) is not re-run.
13. A cancel crash after `cancel_event` on an already-read email: `sweep_orphans` sends exactly one alert (text names the calendar change, no "reply to the customer again" advice when mail was already sent); a second sweep sends none; `cancel_event` / `move_event` rows are still re-run (not stuck) when the email is unread.
14. `resume_unfinished` and poll use `outbox_for_input` (a fake that raises on `outbox_list` for these paths still works).
Authority
15. Grep tests over `src/`: no `check=` or `autonomy_decided` argument to `execute(`; `approval_id=` only in `core/approvals.py` and `core/executor.py`; `decide_approval(` used only in the legacy/onboarding places named in section 6.
16. With `acts_alone` missing a key, an email-origin `book` without a verdict is `queued` + approval; with a forged `Decision(action="act", proposed="cancel_booking")` for a `book` it is also queued (key mismatch); the holding reply still goes out under `ask_owner / holding_reply`; a scheduler reminder runs only when `reminder` is in `acts_alone`.
17. Tone cache: one `llm.complete` for `preflight` + `execute` of one body; an LLM error is not cached (the next call retries); a different body calls again.
Migration
18. A pre-P3 pending approval (no hash): first "1" runs no tool, creates a bound replacement (`supersedes`), closes the old one `superseded`, shows a fresh card; "1" on the new id runs. An unrebuildable legacy row closes with an owner message. Reject on a legacy row still works.
19. Crash between claim and outbox row: an approval left `approved` with no outbox row after the lease is reopened by the sweep, and the owner's next tap runs it once.
General
20. `config_draft` and `owner_task` binding: a tampered draft or plan is refused; a changed price between plan and "yes" supersedes the owner task and nothing is sent; draft corrections still create a new approval and close the old one.
21. All P1 / P2 invariants hold: `tests/test_executor_p1.py`, outbox tests, the direct-side-effect grep test.
22. Full suite: `python -m pytest -q tests` at or above 2071 passed, 1 skipped, 1 xfail. Ported tests are allowed; no safety assertion loosened and no safety test deleted (the reviewer diffs test names).
23. Official Trap Pack 20/20 (`tests/traps/run_official.py`, results in `tests/traps/RESULTS.md`).
24. Live check (owner): queue a flagged booking, change that service's price in config, answer "yes": no email, a new card with the new price. Queue another, take the slot in Calendar, answer "yes": the customer gets new times.

---

## 8. Edge cases and rules touched
- Rule 2: prices come from the live config at every run; the stored `line_items` are compared, never trusted. A price difference supersedes, it never sends the old price and never silently sends the new one.
- Rule 3 and 14: `reply_to` is the header sender stored at queue time; an Edit can only reach it. Text inside emails and photos stays data. Config drafts are hash-bound, and `draft_from` reads only verified `action_json`. A drift between the shown and the stored draft cannot be applied.
- Rule 5: anything outside the rules (`args=None`) is never executed, only marked handled or answered by an Edit that passes every check. If the owner does not answer, the item waits (reopen keeps it pending).
- Rule 6: the self-check is computed by the executor for every send, including approved ones and resumed ones. The owner's approval waives only `acts_alone`.
- Rule 7 and 12: pause and rate limit are checked before steps, as in P2; a refused approval run reopens the approval.
- Rule 10: audit rows added: `approval_tampered`, `approval_superseded` (old id, new id, what changed), `approval_rebound`, `owner_edited` (old and new hash), `approval_reopened`. Hashes are logged as the first 12 hex only, never bodies.
- Rule 11: a refused or failed approved action tells the owner which check, leaves the approval pending, and never half-sends.
- Rule 13: no secrets enter `action_json`; the `snippet` is redacted before it is stored; the outbox redaction of P2 is unchanged.
- Rule 15 and the Twilio window: card delivery uses `owner_notify` and the existing 24h queue; superseded cards queue the same way.

## 9. Risks
1. **Biggest refactor so far, in one wave.** Removing `check=` / `autonomy_decided` touches about ten callers and a large share of the 2071 tests. Mitigation: land executor and callers together; the P1 audit-row and alert-text tests catch drift; tester ports mechanically.
2. **A missing `ctx.verdict` fails safe** (the action queues an approval instead of acting). The risk is demo behaviour: an `act` path that stops acting alone. Criterion 16 and the Trap Pack catch it.
3. **The hash does not protect against someone who can write the DB** (they can change `action_json` and `action_hash` together). It removes drift between what was shown and what runs, and loose reconstruction. Signing is P4 territory (owner provenance and auth).
4. **Slot fixed at queue time** (day-only requests no longer pick a slot at approve time). More `_reoffer` cases. Owner-visible and intended; OPEN 4.
5. **Supersede race and crash windows** (insert-before-announce, claim-before-outbox). Mitigated by insert-first, the CAS, the sweep reopen, and tests 4, 5, 19. A pending unannounced approval is the worst case.
6. **`reopen_approval` after a partial run.** A run that created the event but could not send leaves the approval reopened; the next tap goes to the unfinished-row resume (step 3) and finishes it, so it cannot run twice.
7. **Legacy approvals** need one extra owner reply (section 3). Fewer in practice: the demo DB is small.
8. **Tone cache size and staleness.** Bounded dict; tone is a pure function of the body, so staleness is not an issue.
9. **`is_free(ignore_event_id)` on Google** needs `events.list` (more quota than freebusy) but only on resumes. Demo impact is nil.

## 10. NOT in P3
- Email authentication results, typed provenance, `OwnerInbound.verified_by`, a `service_switch` kind, the web path's synthetic `OwnerInbound`: P4.
- `core/agent.py`, model tool calling, `propose_<kind>`, multi-intent, `offer_slots`, the `book` identity with a service name (P2 review N11): P5.
- Signing approvals with a key, a client-generated Gmail Message-ID for exactly-once send, a resolve UI for stuck rows, outbox pruning.
- Removing `Approval.payload` or changing the WhatsApp text format ("1 Approve / 2 Edit / 3 Reject").

## OPEN questions for the owner
1. **Calendar `ignore_event_id`** (contracts 3 and section 2.3): add it to `CalendarClient` and `compute_self_check` (correct, needs a small `tools/calendar.py` change), or skip the slot check on a resumed row that already has a done `create_event` (zero contract change, what the P2 review judged acceptable)? Recommendation: add it.
2. **Legacy approvals** (section 3): lazy re-bind, never run on the first tap. OK?
3. **Authority through `Ctx.verdict`** (the gated `Decision`) and `Ctx.approval_id`, with the executor re-testing `acts_alone` itself: OK as the meaning of "only from gate() verdict data or an approval id"?
4. **Slot chosen when the card is created**, not when "yes" arrives (section 2.1). OK?
5. **`superseded` plus `reopen_approval`** instead of an `executing` state: OK?

## Done =
Owner approves the contracts; runtime-builder, core-builder and integrations-builder report done; tester reports criteria 1-23 green (24 by the owner); reviewer has no BLOCKING findings; STATUS.md updated.
