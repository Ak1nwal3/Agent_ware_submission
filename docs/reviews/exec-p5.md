# Review: exec-p5 (multi-intent email + owner chat, read-only tool loop)

Scope: `git diff e592cc8` plus untracked `core/multi.py`, `core/owner_bookings.py`, `core/read_tools.py`, `tests/test_p5_*.py`.
Checked against docs/plans/exec-p5.md (Owner decisions Q1-Q10, criteria 1-42), the later owner decision (a clarify inside a
multi-ask email is asked in the same email), AGENTS.md rules 1-15, SPEC section 7.

Result: 4 BLOCKING, 9 NIT.

## BLOCKING

### B1. Voice transcript can write the blocklist directly (rule 14)
`src/backoffice/core/owner_commands.py:215`
After `_transcribe` (line 196-200) the voice note's `media` is cleared, so `bl = None if msg.media else _BLOCKLIST.match(text)`
now matches a transcript. A voice note "block x@y.com" / "unblock ..." changes `cfg.blocklist` with no draft. Rule 14: "A voice
note or photo becomes a draft, never a direct write"; transcript text is data. (The typed grammar is the P4 owner exception;
it was never extended to voice. The plan only extends voice to pause/resume, criterion 32.)
Fix: `bl = None if (msg.media or voice) else _BLOCKLIST.match(text)` and the same `or voice` guard on `_BLOCKLIST_VIEW` is
optional (read-only). Add a test: voice "block spam@x.com" -> no blocklist change.

### B2. A multi-ask email in a reschedule thread drops the other asks without decide or an owner card (rule 1, rule 5)
`src/backoffice/core/multi.py:122` with `src/backoffice/core/pipeline.py:117-120`
`M.run` returns `None` when `th0.offered_booking_id` is set; the pipeline then continues on the single path using only the
top-level fields. Every other ask (e.g. "move me to Friday 3pm, and add a unicorn ride") never goes through
decide -> self-check -> act-or-ask: the reschedule acts alone and the unknown item is silently lost unless the extractor
happened to set an email-wide flag. (The `_other_pending` `None` is safe because the pending check later holds the input.)
Fix (pipeline.py, after the `M.run` call): if `M.is_multi(ext)` and `multi is None` and no force-owner flag already routes it
to the owner, set `decision = Decision(action="ask_owner", proposed="none", reason="several requests in a reschedule thread",
needs_owner_because=...)` instead of deciding on the top-level fields. Test: multi-ask in a thread with `offered_booking_id`
-> no move, one owner card.

### B3. Chat cancel / reschedule / approve act on a fuzzy or model-supplied match (criteria 35, 37; review focus f)
`src/backoffice/core/owner_bookings.py:43-56` and `:128-147`
- `_pick` matches `name in client.name` or `name in client.email` (substring). "Ann" with one upcoming "Joanna" (or
  "joannathan@...") is a single hit and the booking is cancelled at once, with a cancellation email to that customer. That is
  an ambiguous match acted on, irreversibly.
- `intent.booking_id` / `intent.approval_id` come from the router model and are trusted if they exist ("Never invent ids" is
  only a prompt line). "cancel Ada's 3pm" -> `booking_id=3` cancels booking #3.
- `resolve_card` has the same substring rule for Approve.
Fix: (1) accept an id only if it appears as a number token in the owner's own text (`re.search(rf"\b{id}\b", text)`; pass the
text in, or check in `run_intent`), else ignore the id and resolve by name; (2) name match = equal to the full name, or equal
to one whole word of the name, or equal to the email / email local part (case-insensitive); anything else, or 2+ hits, gets
the numbered "Which one?" list. Tests: "Ann" vs "Joanna" -> nothing cancelled; a hallucinated id not in the text -> not used.

### B4. Tool loop never runs with the real OpenAI SDK
`src/backoffice/core/openai_client.py:55-56`
`chat.completions.parse(..., tools=fns)` requires every function tool to be `"strict": True` (openai 3.62.2,
`lib/_parsing/_completions.validate_input_tools` raises `ValueError: ... is not strict`). `fns` has no `strict`, so every live
call raises `ValueError`, is retried once, becomes `llm_error: ValueError`, and `classify.py:41` falls back to a plain
`complete()`. Safe (fail closed), but W2 is dead in production, every email writes a `read_tools_fallback` audit row, and
criteria 24-30 only pass because tests mock `parse`.
Fix: `{"type": "function", "function": {"name": ..., "description": ..., "parameters": t.params_schema, "strict": True}}`.
The `read_tools.TOOLS` schemas are already strict-compatible (all properties required, `additionalProperties: false`). Add a
test that calls `openai.lib._parsing._completions.validate_input_tools(fns)` without a network call.

## Owner-requested check: unfocused voice follow-up merges into the pending draft
Verified from code; NOT a finding. Path for photo draft (no focus) -> voice "also open Sundays":
`owner_commands.py:196-200` transcribes and clears media -> not caught by `_SWITCH`, blocklist, read-only commands,
`_APPROVAL`, `_YES/_NO` -> `target` is None so line 456 is skipped -> `open_draft = pending_draft(st) is not None` is True
(`onboarding/draft.py:205`, any pending `config_draft`, no focus needed) -> `route_many`; a `setup_change`, `chat` or `unclear`
intent (and the single-intent fallback when the model's list is empty/low-confidence) goes to `onboard()` (line 495) ->
`onboarding.handle_owner_message` -> `service.py:213-241`: `pending_draft` found -> `merge_changes` into one new row and the
old row is marked `edited` (superseded). Exactly one pending draft remains. `onboard()` runs at most once per message, so two
setup intents do not double-merge. Residual risk (not blocking): if the router labels the voice text as another kind (e.g.
`business_question`), it does not reach onboarding; the test with explicit `set_focus` does not cover the unfocused path, so
the tester should add the unfocused variant.

## Checked and clean
- (a) Each multi part runs `decide()` (`multi.py:149`); acting parts go through `execute()` with a gated `ctx.verdict`; the
  assembled email is self-checked once (`multi.py:242`) with all `line_items`; a failed check holds every part. Per-part audit rows.
- (b) One email per input; booking + sections via `render_booking_email(extra_sections)`, `items = bi + items`; merged quote
  table/total (`multi.py:214-219`); question prices come from `answer_parts` items; clarify questions are code templates.
  `BookArgs.line_items` is only used by checks, so extra lines never change a booking's price.
- (c) `_key` adds `part` only when > 0; approval runs key on `approval:{id}` so no collision with the email's rows; crash
  resume goes through `_resume` (all unfinished rows of the input) before any re-decision; replay guard on a done send.
  `intent_part`/`collect_replies` are set/reset in a `with` inside the owner handler thread; scheduler origin is excluded.
- (d) Held cards carry `part` in the hash-bound `ApprovedAction`; cards before the email; `cards_ok` gate; complaint/refund in
  any ask and force-owner flags take the whole-email holding path.
- (e) Registry is a fixed dict, no write path; `client_bookings`/`thread_history` take no args, bound to `client_id`/history;
  results wrapped as DATA and capped; 4-call cap; skipped while paused; audit row per call (store + audit redact).
- (f) Every owner side effect runs under the message proof; D8 tone skip requires origin owner + `approval_edit` provenance +
  valid proof + `_approved` (edited, ref and recipient match). Chat cancel renders the email in code with disclosure.
- (g) `resolve_any` re-checks `in_hours` and `is_free`, `choose_slot` re-checks again; `clarify_count` counts once per input;
  3rd clarify becomes a card; `offer_kind` "time" vs "taken" is written with the thread.
- (h) Transcripts are redacted before the audit row; `read_tool` args go through `audit()` redaction.

## NIT
1. `src/backoffice/core/executor.py:210-213` the `_COLLECT` early return sits above the docstring, so `notify_owner` lost its
   docstring. Move the `if` below the docstring.
2. `src/backoffice/core/openai_client.py:59-66` any exception from `parse` (including bad model JSON or
   `LengthFinishReasonError`) is labelled `llm_error` and triggers the plain-call fallback plus a paid retry. Plan says the
   fallback is for API errors only. Limit to `openai.APIError` subclasses; anything else -> `unclear` with no cause.
3. `src/backoffice/core/owner_intent.py:42` intents below `MIN_CONFIDENCE` are dropped silently when another intent is good;
   the owner is not told part N was ignored (criterion 31 says failed parts are named). Count them into `cut` or add an
   "I did not understand part N" line.
4. `src/backoffice/core/multi.py:324` a thread with an acting part AND an open clarify question is set to `done`; use
   `waiting_client` when `clar` was sent.
5. `src/backoffice/core/pipeline.py:476` / `multi.py:167` `clarify_count` is never reset after a booking succeeds, so months
   later the first clarify on the same thread goes straight to the owner. Reset it when the thread status becomes `done`.
6. `src/backoffice/core/multi.py:185-186` in a multi-ask email a taken time is held for the owner instead of offering fresh
   times (single path offers them; criterion 8 wording). Acceptable as safe, note it in the plan.
7. `src/backoffice/core/read_tools.py:71-77` a raising tool (bad `day`) is not audited; wrap `fn(args)` and audit the error
   before re-raising.
8. `src/backoffice/core/owner_bookings.py:108` reschedule `choose_slot` sees the booking's own event as busy, so moving by
   less than its duration is refused. Pass the own event id to the free check if the calendar wrapper supports it.
9. `src/backoffice/core/owner_commands.py:441` a voice "yes"/"1" with a focused config draft applies it; per D7 this is
   allowed (owner number + proof, readable draft), but a misheard transcript approving config is worth a confirm line
   ("Heard: 'yes'. Applying draft N.") in the reply.

## Round 2

Status of round 1 findings: 3 of 4 BLOCKING resolved, B3 partly open. 8 NITs resolved, NIT 1 skipped by the owner.

| R1 | Status | Where checked |
| --- | --- | --- |
| B1 voice -> blocklist | RESOLVED | `owner_commands.py:216-220` refuses `bl and voice`, audits it and tells the owner |
| B2 multi fall-through drops asks | RESOLVED | `pipeline.py:116-130` `multi_fell` -> ask_owner |
| B3 fuzzy / model-supplied match | **OPEN (partial)** | name matching fixed (`_name_hit`); the id check can still be fooled, see R2-B1 |
| B4 tools not strict | RESOLVED | `openai_client.py:66` `"strict": True` |
| NIT 1 docstring | SKIPPED (owner) | |
| NIT 2 fallback only on API errors | RESOLVED | `_api_error`; `complete()` no longer retries a `ValueError` |
| NIT 3 dropped low-confidence intents | RESOLVED | `owner_intent.py:46` counts them in `cut` |
| NIT 4 thread status | RESOLVED | `multi.py:334` |
| NIT 5 clarify_count reset | RESOLVED | `pipeline.py:265`, `multi.py:335` |
| NIT 6 taken time in multi | RESOLVED | `multi.py:186-194` |
| NIT 7 raising tool audited | RESOLVED | `read_tools.py:74-80` |
| NIT 8 own event not busy | RESOLVED | `owner_bookings.py:125-128` |
| NIT 9 voice approval confirm line | RESOLVED | `owner_commands.py:328-329` |

### BLOCKING

**R2-B1 (B3 still open): `_typed` accepts an id that is part of a time or a different number.**
`src/backoffice/core/owner_bookings.py:40-42` and its callers at `:64` and `:148`.
`(?<!\d){n}(?!\d)` only rules out neighbouring digits. The R1 example still works:
- "cancel Ada's 3pm" with a model-supplied `booking_id=3`: "3" is in "3pm", so booking #3 is cancelled and its client is emailed, whoever that client is.
- "move Ada to 12:00": "12" counts, so booking #12 is moved.
- In a multi-intent message the text is the whole message. In "approve 12 and cancel Ada", a cancel intent with `booking_id=12` passes the check.

Phone numbers are safe, because the digit lookarounds reject them. Times and numbers from other intents are not. That is not acceptable for an irreversible cancel that emails a customer.

Fix, both parts small, in `owner_bookings.py`:
1. Count an id only when it is written as an id. Use `rf"(?:#\s*|\b(?:booking|task|no\.?|number)\s*#?\s*){int(n)}(?![\d:.])(?!\s*(?:am|pm|h)\b)"` with `re.I`. A bare "cancel 12" then gets the numbered list, which is one more message and still safe.
2. If `intent.client` is also set and the booking or card found by id does not pass `_name_hit` for that name, act on nothing and send the numbered list.

Tests: "cancel Ada's 3pm" with `booking_id=3` cancels nothing. "move Ada to 12:00" with `booking_id=12` moves nothing. "approve 12 and cancel Ada", where the cancel intent carries `booking_id=12`, cancels nothing by id. "cancel booking #3" still works.

### Regression checks (clean)
- **B2 `multi_fell`:** it only runs when `M.is_multi(ext)` (2+ asks, or asks plus `more_requests`). Single-ask emails, `asks == []`, triage inputs and blocked senders never reach it. It fires only when `M.run` returned None: force-owner flags (decide already asks the owner), a pending thread, a reschedule thread, or a per-part flag with no held part. Complaint and refund keep the holding path. Small side effect, acceptable: in a thread already waiting on the owner, the card reads "several requests ..." instead of "follow-up in a thread already waiting on #N".
- **B3 `item.body_text`:** the owner `InboundItem` is never fed to `pipeline._run`, `decide()` or the self-check. The only other `body_text` reader is `decide.py:71` (customer items only). Audit rows use the subject, and the executor never serialises the item. No regression. The transcript copy is the redacted, inspected text.
- **NIT 6 with `offer_kind` / `_is_pick`:** a taken-slot question in a multi email stores its offers with kind "taken" (`multi.py:343-345`). A later reply that picks one goes through `_is_pick`, which sends it to the owner, the same as the single path. A time question stores "time". A taken question with no free offers stores an empty marker. Calendar-off `ActionBlocked` from `render_offer_question` is caught by the existing handler and holds the booking part. The 3rd-clarify rule is applied before a taken offer too (`multi.py:188`).
- **NIT 5 reset with the replay guard:** the reset only happens when the thread status becomes `done`, which needs a real acted outcome. A replayed clarify input still has its `clarify_counted:{item.id}` key, so it neither counts again nor skips the 3rd-clarify check. A multi replay returns before the thread update. Acceptable: a thread that acts (for example a question that gets answered) gets a fresh 2-clarify allowance.
- **NIT 8 `ignore_event_id`:** the only new caller passes `b.calendar_event_id` of the booking being moved (`owner_bookings.py:128`). The executor's self-check takes `own_event_id` from the stored booking named in the hash-bound `RescheduleArgs.booking_id` (`executor.py:970-973`). So no other event can be ignored.

### NIT
- R2-N1 `owner_intent.py:46`: low-confidence or unclear entries now count as "cut". A message with one clear request plus a stray `unclear` entry goes down the multi path and tells the owner "I did not do 1 more request(s). Please send them again." Consider counting only `confidence >= MIN_CONFIDENCE` overflow, or saying "part N was unclear".
- R1 NIT 1 (the `notify_owner` docstring) is still open, by owner choice.

## Round 3 (targeted: R2-B1, R2-N1 only)

| Finding | Status |
| --- | --- |
| R2-N1 "cut" counts unclear leftovers | RESOLVED: `owner_intent.py:46` counts only overflow beyond 3; reply text says "too many at once" |
| R2-B1 id check can be fooled | **OPEN (narrow)**: the R2 examples are fixed, but ordinals, "o'clock", "p.m." and "5,000" still pass |

### What I ran
I ran `_typed(n, text)` (`owner_bookings.py:46-55`) against the live module:

- **Refused correctly:** `cancel Ada 3pm` (3), `move Ada to 12:00` (12), `cancel 12.30`, `cancel x12`, `call 08012345678` (801). Phone numbers and an "x12" prefix are safe.
- **Still accepted (should be refused):**
  - `cancel 12th` -> 12
  - `cancel 12th Dec booking` -> 12
  - `move 3 p.m. slot` -> 3
  - `cancel 3 o'clock` / `cancel 3 oclock` -> 3
  - `number 5,000` -> 5
  - `cancel 12-1pm` -> 12
- **Accepted, as intended:** `booking 12`, `cancel #12`, `cancel booking 12.`, `reschedule 12 to friday`, `no. 12`.

### BLOCKING
**R3-B1** `src/backoffice/core/owner_bookings.py:54`. The negative lookahead after the id does not reject a following letter, comma, hyphen, apostrophe, "p.m." or "o'clock". "cancel 12th" plus a router-supplied `booking_id=12` with no client named cancels booking #12 and emails that customer. The `_owned` name cross-check only helps when a client is named.

The fix is one regex line, which I tested on all the cases above (the bad ones are refused, the good ones still pass):
```python
pat = (rf"(?<![A-Za-z]){words}\s*#?\s*(?<!\d){int(n)}"
       r"(?![\d:,'\-]|\.\d|[A-Za-z]|\s*(?:[ap]\.?\s?m\b|h\b|o'?clock\b))")
```
Add test cases: `cancel 12th`, `move 3 p.m. slot`, `cancel 3 o'clock`, `number 5,000`, `cancel 12-1pm` -> False.

### Checked and clean
- **SIBLINGS** (`owner_bookings.py:41`) is a ContextVar, not a plain module global. Its only writer is `run_intent` (`owner_commands.py:480`), which sets it at the start of every intent, the single-intent path included. That runs inside `handle_owner_message` under `_LOCK`. The only readers are `cancel` / `reschedule` / `resolve_card`, and they are reached only through `run_intent`. A ContextVar is per thread, so a value can't cross threads. There is no `reset()`, so a value can survive in a reused worker thread's context until the next message. But it is overwritten before every read, and a stale value could only make `_typed` refuse, which fails closed. NIT, optional: use `tok = SIBLINGS.set(...)` / `SIBLINGS.reset(tok)` in a `finally`.
- **Sibling rule:** an id held by a different-kind sibling is refused on both sides (the lead's decision), so it fails closed. Two intents of the same kind may share an id, which is fine.
- **"12 1" approval grammar:** `_APPROVAL` (`owner_commands.py:24`, matched at `:440`) is unchanged and runs before routing, so explicit `<id> <1|2|3>` replies never reach `_typed`. `_typed(12, "approve 12", _CARD_WORDS)` is True as expected.
