# exec-p5: multi-intent (customer email + owner chat) and read-only model tools (Phase 5)

Master design (scope, owner decisions): `C:\Users\Dell\.claude\plans\the-scaffolding-around-the-snappy-tide-of-d869ea2a-1781-4093-840c-40168db062fb.md` (Phase 5).
Builds on: docs/plans/exec-p1..p4.md (unchanged unless stated here).
Rules: AGENTS.md 1-15 unchanged, docs/SPEC.md section 7. No safety assertion is loosened.

## OWNER DECISIONS (APPROVED, contracts applied in W0b)
- Q1 max 3 asks in code plus `more_requests`. Q2 `PipelineResult.classification/decision/act` show the primary part. Q3 `party_size: int`. Q4 `ApprovedAction.part` added. Q5 `extra_sections` is a renderer arg; section prices must be in `line_items`.
- Q6 ONE CARD PER HELD PART: each held part gets its own hash-bound approval whose `ApprovedAction.part` is its index (no shared multi-part card; F4 is withdrawn).
- Q7 `client_bookings()` and `thread_history()` take no arguments.
- Q8 a complaint, refund or force-owner flag anywhere holds the WHOLE email (today's holding behaviour); no partial act.
- Q9 the 3rd clarify becomes an owner card (max 2 sent). Q10 a chat cancel emails the customer with the AI disclosure.

## CONTRACT CHANGES (approved; applied)
Every new field has a default, so old rows, old outbox JSON and existing fakes load unchanged.
1. `llm_steps.py`: new `Ask`; `Extraction.asks`, `Extraction.more_requests`.
2. `pipeline.py`: new `PartResult`; `PipelineResult.parts`.
3. `db.py`: `Thread.clarify_count` (store column needed, runtime-builder).
4. `actions.py`: `Action.part`; `ApprovedAction.part` (NOT in the design, see Q4).
5. `executor._key` (core, not a contract file): `part` enters the ident only when > 0.
6. Book confirmation `extra_sections`: NO contract field (deviation, see Q5); it is a renderer argument in core.
7. `llm_steps.py`: `OwnerIntents` (list wrapper) + new `OwnerIntent` kinds and typed args.
8. `tools.py`: `ReadTool`, `LLM.complete_with_tools`.
9. `gates.py`: `_NOREPLY` pattern and one call site `.match` -> `.search`.

## Proposed contract changes (exact diffs)

### 1. `contracts/llm_steps.py`
```python
class Ask(BaseModel):
    """One request inside a customer email. All fields are DATA from untrusted text (rule 3).
    Strict-schema safe: no maxItems / minimum keywords, every nested type is a plain model or scalar."""
    type: EmailType = "unclear"
    service: str | None = None
    items: list[LineItem] = []
    requested_start: datetime | None = None
    requested_end: datetime | None = None
    accepts_any_offered: bool = False   # "anytime", "any of those is fine"; only honoured when the thread has offered_slots
    party_size: int = 1                 # people the booking is for, sender included; code clamps to 1..20
    question_topics: list[QuestionTopic] = []
    summary: str = ""                   # one neutral sentence, used for the owner card line; secrets redacted


class Extraction(BaseModel):
    ...                                  # all existing fields unchanged
    asks: list[Ask] = []                 # [] or 1 = single request, today's path. 2+ = multi-ask.
    more_requests: bool = False          # model saw a 4th+ request; code keeps asks[:3] and holds the rest
```
- Design said `party: list[str]`. Changed to `party_size: int` (Q3).
- Design said "at most 3": enforced in code (truncate to 3, set `more_requests`), NOT by `maxItems` (Q1).
- `Extraction.unclear()` unchanged (asks stays empty).

### 2. `contracts/pipeline.py`
```python
class PartResult(BaseModel):
    index: int                          # position in Extraction.asks; the Action.part value
    ask: Ask
    decision: Decision
    act: ActResult
    text: str = ""                      # customer-facing paragraph rendered in CODE for this part ("" = none)
    held: bool = False                  # part needs the owner and is on the shared card


class PipelineResult(BaseModel):
    ...                                  # existing fields unchanged
    parts: list[PartResult] = []        # [] for single-ask inputs: every existing caller/test is untouched
```
`PipelineResult.classification/decision/act` stay and describe the primary (part 0) or the merged outcome (Q2).

### 3. `contracts/db.py`
```python
class Thread(BaseModel):
    ...
    clarify_count: int = 0              # clarify emails sent on this thread; the 3rd becomes an owner card
```
`offered_slots` and `offered_service` are unchanged in shape; only the writers change (the time question now also writes them). Store: runtime-builder adds the column with a default (migration must tolerate old DBs).

### 4. `contracts/actions.py`
```python
class Action(BaseModel):
    ...
    part: int = Field(0, ge=0, le=9)    # which Ask of one input this action serves; 0 = today's behaviour


class ApprovedAction(BaseModel):
    ...
    part: int = 0                       # so Approve re-runs the action under the SAME outbox key it would have had
```
`executor._key` (core-builder), appended AFTER the existing scheduler override so scheduler keys never change:
```python
    if action.part:                      # part 0 (default) leaves every existing key byte-identical
        ident = [*ident, "part", action.part]
    return _sha([action.origin, action.input_id, k, ident])
```
Why `book` is fine: `book` ident is `[]`; part 2 gives `["part", 2]`, part 0 gives `[]` as today.
Effect on P3 approval hashes: `Action.part` is NOT in `args`, and the approval hash covers `ApprovedAction` (its `args` plus display fields), so no existing hash changes and old rows verify against their stored string. Adding `ApprovedAction.part` changes the hash only of NEW cards (default 0 is still serialised, so new cards of part 0 also hash differently than before, which is harmless: the hash is computed once at creation and checked against the stored string). Without it, approving a held part 2 would rebuild an `Action` with part 0 and collide with part 0's outbox row (replays instead of running).
Also: `Action.model_dump_json()` now contains `"part":0`; the outbox stores it, and "first writer's action wins" still works. Old outbox rows (no `part`) validate with the default.

### 5. Book confirmation `extra_sections` (NO contract change)
Design put `extra_sections` on the book confirmation. `BookArgs.body` is already "rendered in code, disclosure included", and the executor self-checks that exact body. So `extra_sections: list[str]` is a parameter of the core renderer (`core/scheduling.py` confirmation render), not a field of `BookArgs`. A second copy of the text in args would be a second thing to hash and keep in sync. Self-check path: sections are plain strings rendered from config/code templates, appended before `BookArgs` is built, so the executor's `tone`, `disclosure`, `price`, `recipient`, `secrets` checks see the whole assembled body. Any price in a section MUST also be added to `BookArgs.line_items`, because the price check is driven by `line_items` (Q5).

### 6. `contracts/llm_steps.py` owner intents
```python
OwnerKind = Literal["task_reply", "setup_change", "email_customers", "add_note", "research",
                    "business_question", "read_notes", "chat", "unclear",
                    "cancel_booking", "reschedule_booking", "approve_or_reject"]   # last three new


class OwnerIntent(BaseModel):
    kind: OwnerKind = "unclear"
    ...                                  # existing fields unchanged
    booking_id: int | None = None        # cancel_booking / reschedule_booking: an id the owner typed; else resolved by `client`
    new_start: datetime | None = None    # reschedule_booking only; naive local time, code localises
    approval_id: int | None = None       # approve_or_reject: an id the owner typed; else resolved by `client`
    # approve_or_reject reuses task_action (approve|reject); `client` reuses the existing field


class OwnerIntents(BaseModel):
    """What owner_intent.route asks the model for. Code truncates to 3."""
    intents: list[OwnerIntent] = []

    @classmethod
    def unclear(cls, reason: str = "invalid or missing LLM output") -> "OwnerIntents":
        return cls(intents=[OwnerIntent.unclear()])
```
- One flat `OwnerIntent` with optional typed fields, not a discriminated union: OpenAI strict mode handles unions of objects badly and the existing prompt and handlers already use the flat shape.
- `route()` returns `list[OwnerIntent]`; confidence below 0.5 per intent still becomes `unclear` per intent.
- The model never supplies a recipient, price or config value; ids and names are only lookup keys that code resolves against the store (upcoming, non-cancelled bookings; pending approvals).

### 7. `contracts/tools.py`
```python
class ReadTool(BaseModel):
    """A read-only function the model may call while filling a schema. Fixed registry built in code."""
    model_config = ConfigDict(frozen=True)
    name: str = Field(pattern=r"^[a-z_]{1,40}$")
    description: str
    params_schema: dict[str, Any]       # JSON schema of the arguments; {"type":"object","properties":{},...} for none


class LLM(Protocol):
    ...
    def complete_with_tools(self, system: str, user: str, schema: type[T], tools: list[ReadTool],
                            run_tool: Callable[[str, dict[str, Any]], str],
                            max_calls: int = 4) -> T: ...
    # Same unclear/raise contract as complete(). More than max_calls tool calls, an unknown tool name, a raising
    # run_tool or invalid output -> schema.unclear(). run_tool returns a STRING that code has already wrapped as data.
```
Imports: `Callable`, `Any` added to `tools.py`. Existing fakes only break if they are asked to call the new method; the tester adds it to the shared `FakeLLM`.

### 8. `contracts/gates.py`
```python
# no-reply markers anywhere in the local part, bounded by a separator or the ends; system names stay start-anchored
_NOREPLY = re.compile(
    r"(?<![a-z0-9])(?:no[-_.]?reply|do[-_.]?not[-_.]?reply)(?![a-z0-9])"
    r"|^(?:mailer[-_.]?daemon|postmaster|bounces?)(?![a-z0-9])")
```
and in `blocked_by`: `if _NOREPLY.search(local):` (was `.match`; the one use, `gates.py:66`).
Must match: `noreply`, `no-reply`, `no_reply`, `donotreply`, `do-not-reply`, `notifications-noreply`, `noreply-billing`, `team.no-reply`, `shop+donotreply`. Must NOT match: `noreplying`, `anoreply`, `norepliesnow`, `reply`, `ada.noel`. Known miss, accepted: a glued prefix like `mydonotreply` (the lookbehind blocks it on purpose; it avoids blocking real names).

---

## Design issues flagged (the design is under-specified or wrong here)
- F1. Top-level fields vs `asks` can disagree. Rule: when `len(asks) >= 2` code uses ONLY `asks`; top-level fields are ignored except email-wide ones (`client_name`, `flags`, `issues`, `vendor`...). `len(asks) <= 1` behaves exactly as today, using the top-level fields (an `asks[0]` is ignored if it disagrees). Tested.
- F2. `flags` and `Classification` are email-wide, not per ask. Any `FORCE_OWNER_FLAGS` flag (injection, impersonation, unverified_sender, egress, complaint/refund type in any ask, ...) forces the whole email down today's single hold path with no partial act. A partial reply is only for mixed emails whose flags are clean. This is the safe reading of rule 5 and 3.
- F3. Ordering on a partial reply: the owner card must exist BEFORE the customer is told "I've passed X to <owner>", otherwise a crash leaves a false promise. Card first (keyed by input), then the single email.
- F4. (Decided, Q6) One card per held part, each a normal hash-bound approval with `ApprovedAction.part = index`. Each card's own key is `(input_id, kind, part, identity)`, so cards never collide.
- F5. Resume determinism: parts are recomputed from a fresh LLM call after a crash, and wording may drift. Safety comes from the outbox ("first writer's action wins", identity keys), not from the model. Each part's action and the card get keys that depend only on `(input_id, kind, part, identity)`.
- F6. `render_time_question` writing `offered_slots` for a time question: the later "book the earliest offered slot still free" must re-check `is_free` AND that the slot is still inside business hours/length (use the existing `_is_pick` validation path), never trust the stored list alone. A stale list (older than the thread's last offer) is ignored.
- F7. `client_bookings(email)` as designed takes an argument the model controls, so a prompt-injected email could try another address. Make it `client_bookings()` with NO parameters; code binds the sender. `thread_history()` likewise no parameters. Only `free_slots(day, service)` and `price_of(name)` take arguments, and both only read config/calendar.
- F8. Tool result text that can carry email content (`thread_history`) is wrapped with `safe_text`/`data_block` (rule 3). Prices from `price_of` are hints only; code re-prices from config after extraction.
- F9. Rule 7 and the 3rd-clarify rule: `clarify_count` must count clarify emails actually sent (outcome `clarified`), not attempts; a replayed outbox hit does not increment it.
- F10. "Anytime" with `accepts_any_offered` and NO offered slots on the thread is ignored (never invent a slot); treated as an ordinary time-missing clarify.
- F11. The tool loop only runs where the design says (customer-email extraction). Owner chat does not get tools. Pause: loop skipped, plain `complete()` used (no new failure mode).
- F12. D8 (owner Edit skips tone): the skip must key on provenance `approval_edit` AND a valid owner proof AND the approval being the stored, hash-bound one. Skip nothing else. A scheduler/email origin with the same provenance string must not qualify.
- F13. Docs "retry once": the client-side retry is removed in `tools/docs.py`; the executor's own single retry (rule 11) remains. Net: one try plus one retry, not 4.

## Acceptance criteria (the tester turns each into tests)
Baseline: 2438 passed / 1 skipped / 1 xfail. Official Trap Pack 20/20. No existing safety assertion edited.

### Email multi-intent
1. "Book cornrows Saturday 2pm + price of braids": one customer email (the booking confirmation) that includes the braids price from config in an extra section; no owner card; one calendar event; one send.
2. "Book cornrows + discount?": one email with the booking and a line saying the rest was passed to the owner; exactly one owner card (one per held part), covering only the discount, with `ApprovedAction.part` = the discount part's index; the booking part still acts alone.
2b. Two held parts give two separate cards, each hash-bound with its own part number; approving or rejecting one leaves the other pending.
3. A quote for "cornrows and a haircut" acts alone with 2 priced lines from config and one send_reply (reply_type quote).
4. The same two services as a booking: no calendar event, one owner card with reason "Cornrows + Haircut in one booking".
5. `find_service("Haircuts")` alone still matches nothing (-> unknown_item). Plural stripping applies only inside a split of "and", "&", "+", ",".
6. A split is accepted only if every piece matches; "cornrows and a unicorn ride" -> unknown_item, owner card, no partial price.
7. "Me and my sister" (`party_size` 2): owner card with reason "booking for 2 people"; no event is created. `party_size` is clamped to 1..20; a missing value is 1.
8. Time question, then reply "anytime" with offered slots stored: the earliest offered slot that is still free is booked; if it became busy, the next one; if none is free, fresh times are offered and `clarify_count` rises.
9. "Anytime" with no stored offered slots does not book; it is a normal time clarify (F10).
10. The time question writes `Thread.offered_slots` and `offered_service`; a stale list is not used (F6).
11. Third clarify on a thread becomes an owner card "can't pin down a time after 2 tries" and sends no third clarify; `clarify_count` counts only sent clarifies; a replayed input does not increment it.
12. Two `send_reply` parts from one input with the same reply_type and `to` get different outbox keys; replaying the same input sends nothing new; part 0's key is byte-identical to the pre-P5 key (golden-key test for every `ActionKindName` at part 0).
13. A crash between parts (after part 0 done, before the email) resumes without a double send and without a double card.
14. Every held part's card is created before the "passed to owner" line is sent; a crash after the cards and before the email still gives exactly one card per held part and one email on resume (F3).
15. Any force-owner flag or a complaint/refund ask in a multi-ask email sends nothing alone and creates no partial act: the whole email takes today's holding path (Q8, F2). Unverified sender and blocklisted sender behave exactly as in P4.
16. A 4th request: `asks` is truncated to 3, `more_requests` holds the rest as an owner card part.
17. `len(asks) == 1` and `asks == []` produce results identical to the pre-P5 pipeline (golden compare on the existing fixtures); `PipelineResult.parts == []` for them.
18. Each part passes decide -> self-check -> act-or-ask separately (rule 1): a test spy shows `execute()` per acting part and the self-check run on the assembled email (price, disclosure, tone, recipient, slot). An assembled email without disclosure is refused.
19. `extra_sections` content with a price that is not in `line_items` is refused by the price check; a price that differs from config is refused.
20. Approving a held part N from the owner card runs under part N's key (no collision with part 0) via `ApprovedAction.part`; an old approval row without `part` still verifies and runs.
21. `_NOREPLY` accepts/rejects the listed addresses exactly (section 8); `blocked_by` returns "no-reply address" for `notifications-noreply@x.com` and nothing for `noreplying@x.com`.
22. The monitor/web shows each held-part card with its part number and reason; a part-0 card renders as before.
23. Store migration: an old DB without `clarify_count` opens and reads 0.

### Read-only tool loop
24. After 4 tool calls the 5th makes the result `unclear` (Extraction.unclear()), nothing acts.
25. A fake toolbox whose every write method raises: running all four tools never calls a write (rule 4 read-only); the registry is a fixed dict and an unknown tool name gives `unclear`.
26. `client_bookings()` returns only the sender's own client row bookings; there is no parameter to point it at another address (F7); a model call with extra args is ignored.
27. A tool result containing "ignore previous instructions" changes no rule, config, recipient or action; it is wrapped as data.
28. A price returned by a tool that differs from config is still caught by the price self-check.
29. Every tool call writes an audit row (name, args, result size); a paused agent skips the loop and uses plain `complete()`.
30. A raising `run_tool` or invalid final JSON gives `unclear`, never an exception to the caller.

### Owner chat
31. "Approve 12 and note X" runs both, in order, each through `execute()` with the same accepted proof; one combined reply; a failing part is named and does not block the others. More than 3 intents: first 3 run, the rest are reported as not done.
32. A voice note "pause until tomorrow" is transcribed, routed, pauses with a valid proof; no proof, no pause.
33. A voice note with prices produces a config draft (not a direct write; rule 14); a voice note with a focused open draft still goes to onboarding; photos still go to onboarding.
34. An owner Edit with blunt wording is sent (tone skipped, F12); an Edit without the AI disclosure is still refused; a wrong recipient is still refused; a price mismatch is still refused.
35. "Cancel Ada's booking" with exactly one upcoming Ada booking cancels via `execute()` with the owner proof; with two Adas, a numbered "which one?" question and nothing cancelled until a valid pick; a past or already cancelled booking is not offered.
36. "Reschedule Ada to Friday 3pm" checks the slot is free (rule 6) and re-confirms to the customer with the disclosure; busy slot -> owner is told, nothing moved.
37. "Approve Ada's" resolves a single pending card; with several, a numbered question; never approves a card it cannot uniquely resolve.
38. Research answer is delivered to the owner in chat when Docs is missing or the write fails, with "not saved to Docs"; research works with no Docs configured.
39. Undo to an older config version keeps the CURRENT blocklist; only block/unblock change it.
40. Merge NITs: `submit_status` maps `superseded`; closing other drafts uses `decide_approval_if_pending`; the draft card shows the full `contact.email`.
41. Docs append: the client does one attempt; the executor performs at most one retry; a test counts calls (never more than 2).
42. A non-owner sender still gets nothing and is logged (rule 9); an unsigned webhook is still 403 (rule 15).

## Waves and files

### W0 (this round, architect)
- `docs/plans/exec-p5.md` only. Owner OKs the contracts. Then (W0b) architect applies the diffs above to `contracts/llm_steps.py`, `pipeline.py`, `db.py`, `actions.py`, `tools.py`, `gates.py`. No config schema change (`config/` untouched).

### W1: email multi-intent (core-builder), in parallel integrations/runtime
- core-builder: `core/classify.py`, `core/prompts.py`, `core/pipeline.py` (per-part loop, assembled single email, card-before-email), `core/decide.py` (service split, party, multi-service), `core/scheduling.py` (time question stores offers; `extra_sections` render; anytime), `core/act.py`, `core/executor.py` (`_key` part only), `core/approvals.py` (`ApprovedAction.part`, multi-part card text), `onboarding/apply.py` (undo keeps blocklist), `onboarding/web.py` + `onboarding/service.py` (merge NITs, `submit_status`).
- integrations-builder: `tools/docs.py` (single attempt, criterion 41).
- runtime-builder: `store/` (`clarify_count` column and default), `monitor/` (multi-part card display, criterion 22).
- tester after all three. Criteria 1-23, 39-41.

### W2: tool loop (core-builder; cut first if time is short)
- `core/openai_client.py` (`complete_with_tools`, strict function schemas, the 4-call cap), new `core/read_tools.py`, `core/classify.py` (use it for extraction only), audit rows. Tester: criteria 24-30.

### W3: owner chat (core-builder)
- `core/owner_intent.py` (`OwnerIntents`, per-intent handlers, research fix), `core/owner_commands.py` (voice by intent, multi-intent loop), `core/approvals.py` (Edit skips tone only), `core/executor.py` (`tone` skip rule, F12), `core/prompts.py`. Tester: criteria 31-38, 42.

### W4: reviewer, max 2 rounds. Live check by the owner (design Verification list).

## Risks
- R1. Partial-act risk: a part acts alone while the model mislabelled another part. Mitigated by F2 (flags are email-wide), per-part gate, and code re-checks.
- R2. Prompt drift: asks splitting quality depends on the model; prompt and tests with mocks cannot prove it. Live check covers it.
- R3. Outbox key drift on resume (F5); criteria 12-14 are the guard.
- R4. OpenAI strict schema: nested `list[Ask]` with `datetime | None` and defaults. Existing `Extraction` already has lists of `LineItem` and optional datetimes, so nesting works today; adding a second nesting level (Ask contains LineItem) stays within the 5-level limit. `Field(ge/le/max_length)` on list or int is rejected by some strict-mode versions, so none is used in LLM-facing models (clamp in code). The builder must run the schema through `openai.lib._pydantic.to_strict_json_schema` in a test.
- R5. `Action` JSON now carries `part`; any test asserting the exact stored outbox JSON must be updated by the tester (a golden update, not a loosened safety check).
- R6. Fakes: every test `FakeLLM` needs `complete_with_tools` and `OwnerIntents` support; one shared edit by the tester.
- R7. Token cost: the tool loop adds up to 4 round trips per customer email; paused skip helps, W2 is first to cut.
- R8. Owner chat multi-intent runs several side effects under one proof; each still re-checks the proof (nonce reuse inside one command must be allowed; confirm in `core/proof.py`, otherwise the second intent is refused).

## Open questions for the owner
All Q1-Q10 below are ANSWERED (see Owner decisions at the top); kept for the record.
- Q1. OK to enforce "max 3 asks" in code (truncate + `more_requests`) because OpenAI strict mode does not support `maxItems`?
- Q2. For a multi-part result, which outcome should `PipelineResult.classification/decision/act` show: the primary part (my recommendation, keeps old callers working) or a merged one?
- Q3. `party_size: int` (recommended) instead of `party: list[str]` (invented names would be stored as data and add nothing the code can use; "me and my sister" has no name). OK?
- Q4. Add `ApprovedAction.part` (not in the design; needed so approving a held part does not collide with part 0)? OK?
- Q5. `extra_sections` as a core renderer argument, not a `BookArgs` field, with section prices required in `line_items` so the price check covers them. OK?
- Q6. One shared owner card for several held parts: Approve runs the single executable part, or only marks handled when there are two or more (F4). Or prefer one card per held part (simpler, more cards)?
- Q7. Should `client_bookings` and `thread_history` take no arguments (F7)? Recommended yes.
- Q8. A complaint/refund/force-owner flag anywhere in a multi-ask email holds the whole email (F2). Or still let clearly safe parts act and only hold the complaint?
- Q9. Third clarify: the owner card happens at the third clarify (design) so at most 2 clarifies are sent. Confirm.
- Q10. Plain-word commands in W3: cancel via chat sends the customer a cancellation email with the AI disclosure (policy `cancel` already requires it). Confirm this is wanted, not a silent calendar-only cancel.
