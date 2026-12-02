# exec-p2: persisted outbox with idempotency keys (Phase 2 of the owner-approved redesign)

Master plan: `C:\Users\Dell\.claude\plans\the-scaffolding-around-the-snappy-tide-of-d869ea2a-1781-4093-840c-40168db062fb.md` (Phase 2).
Builds on: docs/plans/exec-p1.md, docs/reviews/exec-p1.md. Spec/rules: docs/SPEC.md §7, AGENTS.md rules 7, 10, 11, 12 (and 1-15 unchanged).

## CONTRACT CHANGES FOR THE OWNER TO APPROVE (nothing is edited yet)
1. `contracts/db.py`: new `OutboxStep`, `OutboxEntry` models; five new `Store` methods (`outbox_claim`, `outbox_save`, `outbox_get`, `outbox_list`, `get_booking`). Code below.
2. `contracts/actions.py`: (a) `BookArgs`, `RescheduleArgs`, `CancelArgs` gain `to`, `thread_id` (and `BookArgs` gains `client_id`) so a stored action is self-contained and a resume needs no `InboundItem`; (b) `ConfigChangeArgs` gets a validator (apply needs `draft_id`, undo needs `version_id`); (c) `ActionOutcome` gains `key` and `replayed`; (d) `Policy` gains `outbox: bool`. All new fields have defaults, so existing constructors keep working.
3. Nothing else. `gates.py`, `tools.py`, `config.py`, `llm_steps.py`, `pipeline.py` unchanged. `Approval` is untouched (action hash = P3).

## Owner decisions (recorded)
1. Contract changes APPROVED and applied (db.py, actions.py), including the owner-message claim in the outbox.
2. OPEN 1 resolved: the key uses identity fields, not all args.
3. OPEN 2 resolved: queued owner messages are at-most-once; a stale `running` is shown as unconfirmed on the monitor.
4. OPEN 3 resolved: stuck rows get one owner alert plus a read-only monitor card. No retry/skip commands in P2.
5. OPEN 4 resolved: the message-level claim is approved.

## Goal
`execute()` gets durable memory. Every side-effecting action is a row in an `outbox` table. It is claimed before it runs, each external step is recorded before and after the call, and a finished key replays its stored result. This closes the partial-state failures from the traces (rollback and replay patches, double owner delivery). Safety behaviour is unchanged: a step left half-done with an external send is never blindly repeated.

## Design decisions (each needs the owner's OK only where marked OPEN)
1. **Key.** `key = sha256(canonical_json([origin, input_id, kind, identity]))`. `identity` is NOT all args (OPEN 1, deviation from the lead's wording "canonical args"). Reason: email-origin args come from a nondeterministic LLM (start time, wording). If a crash is followed by a poll retry that extracts a different slot, a key over all args would differ and create a second event. So `identity` is only the fields that name the target of the action:

   | kind | identity |
   |---|---|
   | book | none (one booking per input) |
   | reschedule, cancel | `booking_id` |
   | send_reply | `reply_type`, `to` |
   | email_customers_batch | the single `recipient` (key per recipient, see NIT 2) |
   | sheets_row (append) | `tab`, sha256 of `row` |
   | owner_notify | `purpose`, sha256 of `text` |
   | docs_append | `doc`, `heading` |
   | config_change | `op`, `draft_id`, `version_id` |
   | scheduler origin, any kind | none: `input_id` carries the identity |

   First writer wins: on a repeat of the same key the **stored** `action_json` is what runs or replays. A caller's re-derived args never replace it. The full args are still stored in `action_json` (P3 hashes them).
2. **`input_id` rules (caller contract).**
   - email: `InboundItem.id`.
   - owner chat: the `MessageSid` / `tg:<update_id>`.
   - approval-run: `approval:<approval id>`.
   - web: `web:<form nonce>:<what>`. runtime-builder adds a hidden per-render nonce to the web forms, so a double tap shares a key and a later legitimate tap does not (a Pause, Resume, Pause sequence must not replay the first Pause).
   - scheduler: `job:<job>:<entity>:<discriminator>`:
     - reminder: `(booking_id, local date of booking.start)`. A reschedule changes the start, so the reminder re-arms.
     - follow-up: `(thread_id or quote_id, n)` where n is the follow-up number, so a swallowed counter write can never produce a second n-th follow-up on a later day.
     - daily and weekly report: `(job, local date)`.
   - A customer-effect kind (book, reschedule, cancel, send_reply, batch, docs_append, sheets append) with empty `input_id` is refused with reason `no input_id`. Builders must fix any caller that passes none.
3. **Bypass (no outbox row, audit row only).** `set_pause`, `mailbox`, `sheets_row` with `op=update_cell` (naturally idempotent), and `owner_notify` / `docs_append` with empty `input_id` (cannot be keyed). `Policy.outbox=False` for set_pause and mailbox; the executor handles the other cases.
4. **Claim before policy.** Order in `execute`: origin check -> compute key -> `outbox_claim`. A `done` key returns the stored result (`replayed=True`, a `execute:<kind>:replayed` audit row, no tool call, no pause check since nothing is sent). A live-running key returns `refused: in_progress`. A claimed key then runs the P1 order (autonomy -> pre-check -> self-check -> steps). The final state is saved on every path:
   - done -> `done`
   - refused (paused, rate_limited, a failed check, no booking) -> `failed` with `result.outcome="refused"`. `failed` stays re-claimable, so a left-unread mail retried after Resume reuses the same key and runs.
   - autonomy missing -> `queued` (re-claimable; the P3 approval run claims it)
   - exception -> `failed`

   An executor crash is a `BaseException` or a process death. The executor must NOT catch `BaseException`, so the row stays `running`.
5. **Runner id.** `_RUNNER = uuid4().hex` per process (module global in executor). `outbox_claim` takes it. A `running` row with a different runner is an interrupted run: it is taken over and resumed. A `running` row with the same runner is live: not claimed.
6. **Steps.** Handlers become ordered steps `(name, kind_of_step, fn)`. Before the call: save the step as `running`. After: save it as `done` with its value. The first step not `done` runs next. Rollback (compensation) clears the compensated step so a retry starts fresh.

   | kind | steps (E = external non-idempotent, I = idempotent) |
   |---|---|
   | book | `create_event` E -> `send_confirmation` E -> `store_booking` (internal: look up by event id first, then add) -> `sheets_sync` E (the client row sync from act.py) |
   | reschedule | `move_event` I -> `store_update` I -> `send_confirmation` E |
   | cancel | `cancel_event` I -> `store_cancelled` I -> `sheets_sync` I (update_cell) -> `send_confirmation` E |
   | send_reply, owner_notify, docs_append, sheets append | one E step |
   | email_customers_batch | one row per recipient, one `send` E step each |
   | config_change | `snapshot_before` (stores `before` config JSON) -> `save_config` -> `add_version` -> `decide_approval` (all I) |

   Existing retry-once, rollback, "failed so poll_once does not double-book" and alert texts move into the step runner unchanged. The audit rows keep their tool names and reasons.
7. **Resume rule.** On a takeover of a `running` row:
   - a step `done`: skip, reuse its value
   - a step `running` and I: run it again
   - a step `running` and E: **do not run it.** Set the row `failed` with `result.stuck=<step>`, write an `outbox_stuck` audit row, and send ONE owner alert via `owner_notify` (key `stuck:<key>`): "I stopped midway on <kind>: step <name> may or may not have happened; please check Calendar or Sent mail". Later claims of that row return the stored failed outcome with no new alert. Pending steps after the stuck one do not run. Pause and rate limit are re-checked (`check_send`) before every resumed external step; if they refuse, the row goes back to `failed` (retryable), not stuck.
8. **Message-level claim for owner chat** (this is the honest answer to "does the outbox cover the MessageSid guards"; see the table below). `executor.claim_message(tools, message_id) -> bool` uses the same outbox table with the key `sha256("owner", message_id, "message")` and an empty `action_json`. `handle_owner_message` claims it before `_handle`. `done` or live-running means return at once. Exception inside `_handle`: row `failed` (the owner's resend carries a new MessageSid anyway). Stale `running` (crash): taken over and rerun; per-action keys then dedupe the effects that already happened.
9. **Persist or re-derive `extra`.** The lead's rule: a resumed action must have these values.

   | value | choice | how |
   |---|---|---|
   | `cfg` (config_change) | re-derive | `store.get_config()` at run time. The only value that cannot be re-derived after `save_config` is the *before* config, so the `snapshot_before` step persists `before` in the outbox row. |
   | `approval` (apply) | re-derive | `store.get_approval(args.draft_id)`; NIT 6 check (id match, still pending) stays |
   | `last` (undo) | re-derive | `store.get_config_version(args.version_id)`; the contract validator makes `version_id` mandatory for undo |
   | `booking` (reschedule, cancel) | re-derive | new `store.get_booking(args.booking_id)` (this also removes the "no get_booking" shortcut in proactive.py). The old values for rollback (`old` start/end) are persisted in the `move_event` step value. |
   | recipient, thread, client id (book/reschedule/cancel) | persist | new `to`, `thread_id`, `client_id` args fields, so the stored action needs no `InboundItem` |

   `extra` therefore disappears from `execute()` entirely, except for the transitional `ctx`.
10. **Result persistence.** The stored `result` is `ActionOutcome.model_dump(mode="json")` with `exc` removed. Objects callers consume are rebuilt on replay: `act` -> `ActResult`, `booking` -> `get_booking(id)`, `send` -> `SendResult`, `config` -> `BusinessConfig`, `draft` -> `ConfigDraft`. Replay returns the same keys that callers read today (builder greps every `outcome.result[...]` use).
11. **Fail closed.** If the outbox itself raises (DB error), kinds with a customer effect are `refused` with reason `outbox unavailable` (never send without a record, rule 11). `owner_notify` and `set_pause` proceed without a row and write an audit row (alerts and Resume must still work).
12. **NIT 4: pre-check before steps (book, reschedule, cancel).** After the autonomy check and before the self-check, for every `pause_blocked` or `rate_limited` kind with a body call `check_send(store, cfg, clock, body)`. For body-less pause-blocked kinds check `store.is_paused()`. Map `ActionBlocked` to `refused` with the named reason. No tool call and no owner alert happens on this path (so a rate-limited cancel sends no alert, and the tone LLM no longer runs while paused). Callers must treat `refused` + `paused|rate_limited` from these kinds like the existing paused path: no owner alert, mail left unread, retried on the next poll through the same key. The builder extends `blocked.is_pause_like` or the call-site branch accordingly and reports what it changed.
13. **NIT 2: batch per recipient.** `execute(email_customers_batch)` with N recipients fans out. For each recipient it runs its own `run_self_check` (a caller-supplied `check` is honoured only when N == 1), its own `check_send`, and its own outbox row (identity = the recipient). The result is `{sent, failed, blocked, remaining, stop}`. A stop (paused, rate limited, failed self-check) leaves the rest untried.
14. **NIT 5: owner_notify audit.** Drop the `kind != "owner_notify"` exclusion in `finish`. Audit `execute:owner_notify:<status>` with `purpose=<p> chars=<len>` (no text). The raw and ctx-less sends (`owner_commands._say`, `owner_focus.show`, onboarding `_send`, `owner_intent._say`) get `execute` and `outbox` rows through this same path.

## Proposed contract code

### `contracts/db.py`
```python
OutboxStatus = Literal["pending", "running", "done", "failed", "queued"]


class OutboxStep(BaseModel):
    name: str
    state: Literal["running", "done"]
    value: Any = None  # JSON-safe: event id, message id, sheet ref, old start/end, before-config...
    at: datetime


class OutboxEntry(BaseModel):
    """One keyed side-effecting action. `action_json` is the exact validated Action (empty for an owner
    message claim). `result` is the final ActionOutcome dump; `result["stuck"]` names a step that was
    left running with an external send."""
    key: str  # sha256 hex, primary key
    kind: str
    origin: str
    input_id: str = ""
    action_json: str = ""
    status: OutboxStatus = "pending"
    step: str = ""  # step in progress, else the last step done
    steps: list[OutboxStep] = Field(default_factory=list)
    result: dict[str, Any] = Field(default_factory=dict)
    attempts: int = 0
    runner: str = ""  # process id that holds `running`
    created_at: datetime
    updated_at: datetime
```

`Store` additions (the SQLite store implements them; none touches existing methods):
```python
    # outbox (exec-p2). Never delete rows: they are the idempotency record.
    def outbox_claim(self, entry: OutboxEntry, runner: str) -> tuple[OutboxEntry, bool]:
        """Atomic (one transaction). Returns (row, claimed).
        no row            -> insert `entry` as running, attempts=1, runner=runner     -> (row, True)
        done              -> (row, False)                      # replay
        running, same runner -> (row, False)                   # live elsewhere in this process
        running, other runner -> takeover: runner=runner, attempts+1 -> (row, True)   # interrupted run
        pending|failed|queued -> running, attempts+1, runner=runner -> (row, True)
        The stored action_json/steps are returned untouched: the first writer's action wins."""
        ...
    def outbox_save(self, e: OutboxEntry) -> None: ...  # UPDATE by key; KeyError if missing
    def outbox_get(self, key: str) -> OutboxEntry | None: ...
    def outbox_list(self, status: str | None = None, limit: int = 200) -> list[OutboxEntry]: ...  # newest first
    def get_booking(self, booking_id: int) -> Booking | None: ...
```

SQLite (runtime-builder): `CREATE TABLE IF NOT EXISTS outbox (key TEXT PRIMARY KEY, kind TEXT, origin TEXT, input_id TEXT, action_json TEXT, status TEXT, step TEXT, steps TEXT, result TEXT, attempts INTEGER, runner TEXT, created_at TEXT, updated_at TEXT)` in `SqliteStore.__init__`, next to the existing `CREATE TABLE IF NOT EXISTS` calls. That is the whole migration: an old DB gains an empty table at startup and nothing else changes. `outbox_claim` runs inside `with self._lock` with `BEGIN IMMEDIATE`. `result` and `steps` are redacted with `_redact` before writing (rule 13, same as audit).

### `contracts/actions.py`
```python
class BookArgs(_Args):
    ...                                  # existing fields unchanged
    to: str = ""                         # customer address = the email's header sender
    thread_id: str | None = None
    client_id: int | None = None         # for store_booking / sheets_sync on resume

class RescheduleArgs(_Args):
    ...
    to: str = ""
    thread_id: str | None = None

class CancelArgs(_Args):
    ...
    to: str = ""
    thread_id: str | None = None

class ConfigChangeArgs(_Args):
    ...
    @model_validator(mode="after")
    def _ids(self):
        if self.op == "apply" and self.draft_id is None:
            raise ValueError("apply needs draft_id")
        if self.op == "undo" and self.version_id is None:
            raise ValueError("undo needs version_id")
        return self

class ActionOutcome(BaseModel):
    ...
    key: str = ""            # outbox key ("" = bypassed)
    replayed: bool = False   # True when a finished key returned its stored result

class Policy(BaseModel):
    ...
    outbox: bool = True      # False: naturally idempotent kinds (set_pause, mailbox)
```
The `POLICY` table values are unchanged except `outbox=False` on `set_pause` and `mailbox`. The recipient check keeps comparing `to` with the item sender (rule 3). On a resume without an item, checks are not re-run for steps that were already authorised. Only pause and rate limit are re-checked (decision 7).

## Guards removed: coverage verification
| Guard (where) | Case it covers | Does the outbox cover it? | Plan |
|---|---|---|---|
| `owner_commands.py:176-178` (report/today/summary replay) | a Twilio retry must not post a second report or Sheets row | Yes: the message-level claim (decision 8) returns before `_handle`. Per-action keys alone would NOT: the report text varies with time. | Remove after the claim lands |
| `owner_commands.py:334-335` (replayed yes/no) | a retried "yes" must not approve the NEXT focused task | Only through the message-level claim. A per-action key cannot see it (the replay resolves to a different approval, so a different identity). | Remove; test must cover exactly this |
| `owner_intent.done_before` | a retry must not repeat a note, research or batch side effect | Yes: message claim, plus per-action keys (docs_append, batch recipients) for a mid-message crash | Remove |
| `onboarding/service._find_by_input` | a retry must not build a second draft or version | Yes: message claim. Check its other callers first; if a bare answer uses it to find the open draft, only its retry use is removed and the lookup stays. | Remove retry use |
| `_set_reminder_sent` re-read (proactive) and `dedupe_within` audit scan in `_deliver` | the scan stops a second send if `mark_sent` failed; the re-read stops a stale object overwriting a booking cancelled meanwhile | Scan: yes, replaced by the scheduler key (decision 2); a replayed `done` still runs `mark_sent`, so the flag heals. Re-read: **no.** It is a stale-write guard, not a duplicate guard, and the outbox does not touch it. | Remove the scan and `dedupe_within`; KEEP the re-read (use `get_booking`) and the follow-up counter cap (rule 7) |
| `owner_mail.execute` "remaining recipients" new approval, plus the `audit_rows(...gmail.send)` crash check | partial batch and a crashed batch | Yes: per-recipient keys (decision 13). The approval stays `pending` on a stop, the owner replies "<id> 1" again, done recipients replay and only the rest send. The owner text says "N sent, M waiting". | Remove the second approval and the audit check |
| Double delivery of queued owner messages (`twilio_whatsapp.deliver_queue`, `telegram.deliver_queue`) | two concurrent deliveries, or a crash between send and `mark_owner_message_delivered` | Yes: claim key `ownerq:<id>` per queued message before sending. A stale `running` is NOT resent (at-most-once, see OPEN 2); it is marked unconfirmed and shown on the monitor. | Edit both `deliver_queue`; integrations-builder |

`owner_commands._LOCK` (serialises two DIFFERENT owner commands) and `app._REPLY_LOCK` (Telegram reply rate limit) stay: the outbox dedupes the same key, not concurrent distinct commands.

## Steps per builder

### runtime-builder (owns `store/`, `app.py`, `monitor/`)
1. Implement the five Store methods and the table in `store/sqlite.py` as specified above. Add `get_booking`. `outbox_claim` must be atomic under the store lock.
2. `app.py`: add the hidden per-render nonce to web forms that call `set_pause` or a decision, and build `input_id=web:<nonce>:<what>`. Pass it through to core. Report any other direct side effect left in `app.py`.
3. `monitor/`: a read-only "Outbox" card listing `failed` rows with `stuck`, `running` rows older than 5 minutes, and `queued` rows (from `outbox_list`). No resolve button in P2.
4. `traces/`: nothing.

### core-builder (owns `core/`, `onboarding/`); starts after the contracts and the store land
1. `executor.py`:
   - `_key(action)` per decision 1; `_RUNNER`; the claim and the replay rebuild per decisions 4 and 10.
   - The step runner per decisions 6 and 7 (`running` before each call, `done` after, stuck handling, pre-resume `check_send`).
   - Move the handler bodies (`_h_book`, `_h_cancel`, `_h_reschedule`, `_h_config`) into step lists. Move the booking store write and the client Sheets sync out of `act.py` into the `book` steps.
   - Pre-check (decision 12), batch fan-out (decision 13), `execute:owner_notify` rows (decision 14), fail-closed (decision 11).
   - `claim_message(tools, message_id)`.
   - Remove `extra=` (`cfg`, `approval`, `last`, `booking`); callers pass ids (decision 9). Remove the `extra=` uses in `records.py:245,297`, `onboarding/apply.py:64` and `pipeline.py:179`.
2. Call sites: set `input_id` per decision 2 and fill the new `to`, `thread_id`, `client_id` fields. `proactive.py` builds the scheduler ids. `owner_commands.handle_owner_message` calls `claim_message`. Remove the guards in the table above (all except the integrations ones). Make sure callers treat `refused` + `paused|rate_limited` as in decision 12.
3. `owner_mail.execute`: one batch `execute`, "N sent, M waiting" text, approval left pending on a stop.
4. Do not edit `contracts/`, `store/`, `channels/`. If `Store` needs anything not listed, stop and report.
5. Run `python -m pytest -q tests` after each module and report any ported tests.

### integrations-builder (owns `channels/`, `tools/`); small, after core
- `twilio_whatsapp.deliver_queue` and `telegram.deliver_queue`: claim `ownerq:<m.id>` via `store.outbox_claim` before sending; `not claimed` -> skip (not an error, not a break); on success `outbox_save` done; on a send failure set the row `failed` so the next call retries it. Keep "stop at first failure" ordering. No other change in `tools/` or `channels/`.

### tester (owns `tests/`)
- Update `tests/fakes.py` (in-memory fake with the five Store methods that behaves exactly as the `outbox_claim` table above).
- New `tests/test_outbox_p2.py` for the acceptance criteria. For a crash, use a fake tool that raises a `BaseException` subclass (`class Crash(BaseException)`) at the chosen step. The executor must not catch it, so the row stays `running`. Then patch `executor._RUNNER` to a new value and call `execute` again with the same action.
- Port tests of removed guards (the scenario stays, the mechanism changes). No safety test is deleted. Update `tests/traps/RESULTS.md`.

### Parallelism (at most 2 at once)
1. architect lands the contracts after the owner's OK (blocking).
2. Wave 1: runtime-builder (store, app, monitor) with tester (fakes, new tests written against the contract). The store is small and the contract is fixed, so core need not wait for the monitor card, only for step 1 of runtime.
3. Wave 2: core-builder alone (the big refactor; every call site).
4. Wave 3: integrations-builder (two `deliver_queue` edits) with tester finishing and running the suite.
5. reviewer last (max 2 rounds).

## Acceptance criteria (tester turns each into a test)
1. **Contracts.** `OutboxEntry`, the five `Store` methods and the new args fields import and validate. `ConfigChangeArgs(op="apply")` without `draft_id`, and `op="undo"` without `version_id`, are rejected. Existing `Action` constructors without the new fields still work.
2. **Store.** `outbox_claim` follows the table: a new key claims; `done` returns `(row, False)`; a live-running key (same runner) returns `(row, False)`; a different runner takes over and `attempts` increments; `failed`, `pending` and `queued` are re-claimable. Two threads claiming one key: exactly one gets `claimed=True`. The table is created on an existing DB file with no loss. `result` and `steps` are redacted (a secret canary never appears in the row).
3. **Key.** Same `(origin, input_id, kind, identity)` gives the same key even when the body or the slot differs (email origin). Two different recipients, bookings or reply types give different keys. A scheduler key does not change when the body changes. Different `input_id` gives a different key.
4. **Replay.** Calling `execute` twice with the same book, send_reply and owner_notify actions: the second returns `replayed=True`, the same `result` keys, and makes zero tool calls. Running `poll_once` twice over the same message yields one event, one email and one booking row. The same `MessageSid` delivered twice to `handle_owner_message` (a report, a "yes", a setup voice note) produces one effect: no second report or Sheets row, no second draft, and a replayed "yes" does not approve the next task.
5. **Web double tap.** Two requests with the same nonce: one effect. Pause, Resume, Pause with different nonces: all three apply.
6. **Crash-resume, book.** Crash (BaseException) after `create_event`, new runner, same action: one calendar event total (create_event called once), one confirmation email, one booking row, and the client Sheets row once. Repeat with the crash after `send_confirmation`: no second email, the booking is stored on resume. The audit shows `done` steps skipped.
7. **Crash-resume, others.** Reschedule crashed after `move_event`, and cancel crashed after `cancel_event`: resume gives one move or cancel and one confirmation email. A crashed `config_change` after `save_config`: resume writes the version row with the persisted `before` snapshot and decides the approval once.
8. **Running send is not resent.** Crash inside the `send_confirmation` or `send_reply` step (step recorded `running`, no result): after the takeover there is no second `gmail.send` call, the row is `failed` with `result.stuck=<step>`, an `outbox_stuck` audit row exists, the owner gets exactly ONE alert, and a third attempt gives no further alert. A crashed idempotent step (`move_event`) is rerun, not stuck.
9. **Pause and rate limit on resume.** A resumed external step is blocked while paused (row `failed`, retryable, no tool call); after Resume it completes with no duplicate.
10. **Each removed guard's scenario is still covered** (the table above), by tests that fail if the outbox claim is absent:
    - a replayed report message has no second Sheets row
    - a replayed "yes" does not approve the next focused task
    - a replayed note, research or batch message repeats no effect
    - a replayed onboarding message builds one draft
    - a reminder whose `mark_sent` failed does not resend on the next tick, and the flag is healed from the replay
    - a follow-up with a swallowed counter failure does not send the n-th follow-up twice on a later day
    - a batch stopped by pause leaves the approval pending, "<id> 1" after Resume sends only the unsent recipients, and no second approval row exists
    - a batch crashed after recipient 2 of 4 resumes with recipient 3, not 2
    - `deliver_queue` called twice concurrently, and again after a crash between send and mark, delivers each queued owner message once
    - the stale-write re-read in `_set_reminder_sent` still keeps a booking cancelled meanwhile unchanged
11. **NIT 2.** A batch of 3 recipients where recipient 2 fails the self-check (wrong customer): 1 sent, 2 and 3 not sent, a reason naming recipient 2, and a separate outbox row per recipient. A single caller-supplied `check` is ignored for N > 1.
12. **NIT 4.** Paused: `book`, `reschedule` and `cancel` return `refused` with `paused`, with zero calendar calls, zero owner alerts and zero tone-LLM calls. Rate limited: the same with `rate_limited`; a rate-limited cancel does not cancel the event and sends no owner alert. After the limit clears, the same key runs and completes once. The inbound mail stays unread.
13. **NIT 5.** Every `owner_notify`, including ctx-less `reply` sends from `owner_commands._say`, `owner_focus.show`, onboarding `_send` and `owner_intent._say`, writes an `execute:owner_notify:<status>` audit row without the message text.
14. **Fail closed.** With the outbox raising, a send_reply is `refused: outbox unavailable` and nothing is sent; an owner alert and `set_pause` still run and write an audit row.
15. **No `extra`.** A grep test finds no `extra=` argument to `execute(` in `src/`. A resume of cancel or reschedule with a fresh process uses only the Store (`get_booking`), the stored `action_json` and the persisted steps.
16. **P1 invariants still hold.** `tests/test_executor_p1.py` and the grep test for direct side effects pass (add `channels/` `deliver_queue` handling to the allow-list only if the claim makes it necessary).
17. **Full suite:** `python -m pytest -q tests` >= 1973 passed, 1 skipped, 1 xfail. No safety test deleted (the reviewer diffs the test names). Ported tests are fine.
18. **Official Trap Pack 20/20** (`tests/traps/run_official.py`, results in `tests/traps/RESULTS.md`).
19. **Live check (owner).** Kill the app between `create_event` and the confirmation send in a DEMO run. On restart the booking completes (or, if killed during the send itself, one owner alert and no second email), with no duplicate event.

## Edge cases and safety rules touched
- Rule 7: the follow-up cap and rate limit stay. The rate limit is checked in the pre-check; the outbox does not count against it, and a replayed `done` sends nothing, so it consumes no budget.
- Rule 10: every `execute` still writes `execute:<kind>:<status>`. New rows: `execute:<kind>:replayed`, `outbox_resume`, `outbox_stuck`. Step values are redacted before storage.
- Rule 11: retry once, then alert. Never half-send, never double-send. A step left `running` with an external send is never repeated (decision 7).
- Rule 12: pause is checked before the claim runs any step, again before each resumed external step, and again by `pause_guard` under the tool.
- Rule 3/14: `action_json` holds only validated args. Config changes still need the confirmed draft; `cfg`, `approval` and `last` are re-read from the Store, not taken from a caller.
- Stored args never replace each other: the first writer's action wins (decision 1). An email-injected change cannot alter a stored action's recipient.
- A DB that predates P2 has no history: replays of items processed before the upgrade are not deduped. The Gmail read flag already covers those.

## Risks
1. **Large refactor of the four hardest handlers into steps.** Mitigation: port one kind at a time; the P1 tests assert the audit rows and alert texts, so behaviour drift shows up.
2. **Ambiguous send.** `gmail.send` can time out after Gmail accepted the message; the retry-once then double-sends. P2 does not change this (it records a step as done only on return). A real fix needs a client-generated Message-ID header and a Sent lookup: not in P2, listed for P5 or later.
3. **`queued` rows and approvals.** P1 pipeline still creates approvals itself, so `queued` rows are rare until P3. The status exists and is tested at store level.
4. **Replayed result objects.** Rebuilding `act`, `booking`, `send` from JSON could miss a field a caller reads. Mitigation: criterion 4 asserts the same result keys, and the builder greps every `result[...]` read.
5. **`input_id` discipline.** A caller with a wrong or reused `input_id` either dedupes a legitimate action or never dedupes. Mitigation: the `no input_id` refusal, the web nonce, and criteria 4-5.
6. **Stuck rows pile up.** No resolve UI in P2; the monitor lists them. A stuck booking has a customer waiting, hence the owner alert.
7. **Pre-check change for rate limit** means a rate-limited book or cancel now waits for the next poll instead of going through create-then-rollback. It is the intended behaviour (NIT 4) but changes timing in demo mode.

## OPEN questions for the owner
1. **Key over identity fields, not all args** (decision 1). Safer against LLM drift between a crash and the retry; the stored action still keeps all args. OK?
2. **Queued owner messages after a crash between send and mark:** at-most-once (not resent, shown as unconfirmed on the monitor) or at-least-once (resend once)? The plan picks at-most-once because the NIT to close is double delivery; the cost is a message that may be lost in a crash window.
3. **Stuck rows:** is a read-only monitor card plus one owner alert enough for P2, or do you want an owner command ("retry <id>" / "skip <id>") now?
4. **Owner message claim** (decision 8) is a small extension of the outbox beyond Actions. Without it the "yes" replay guard cannot be removed safely. OK?

## NOT in phase 2
- Approval action hash, `Approval.action_json` / `action_hash`, re-validation on approve, binding a self-check to the action (P1 NIT 3): P3.
- Email auth results, typed provenance, `OwnerInbound.verified_by`, a `service_switch` kind (P1 NIT 7): P4.
- `core/agent.py`, model tool calling, `propose_<kind>`, multi-intent, `offer_slots`: P5.
- Client-generated Gmail Message-ID for exactly-once send, a resolve UI for stuck rows, outbox pruning.
- No change to `gates.py`, `core/safety.py`, `scheduling.py`, the LLM protocol or the pipeline's approval creation.

## Done =
Owner approves the contracts, runtime-builder and core-builder (then integrations-builder) report done, the tester reports criteria 1-18 green (criterion 19 by the owner), the reviewer has no BLOCKING findings, STATUS.md updated.
