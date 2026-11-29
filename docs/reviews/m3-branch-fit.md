# Review: origin/m3 (32f2ff5) fit with master (2403392)

Scope: M3 onboarding on branch `origin/m3` (based on M1 `c2e741d`), judged on its own and against
master's M2/M2b/M2c owner loop. Rules: AGENTS.md 1-15 (focus 3, 9, 10, 12, 14), spec §3a.
Test run (throwaway worktree on origin/m3): **140 passed, 1 failed** (`test_e2e_m1.py::test_trace_writer`,
`ModuleNotFoundError`, a PYTHONPATH/`traces` import issue in the scratch run, not M3 code).

**Verdict: merge the M3 code (onboarding/, store, contracts) as-is plus 2 small fixes, then wire it.
Not reachable from master today: master's `core/owner_commands.py:75-77` answers every `config_draft`
id with "not supported yet", and free text or photos go to `help_text`.**

## 1. M3 code on its own

What is solid:
- Draft only: `store.save_config` is called only from `apply.approve` (`onboarding/apply.py:62`) after
  `<id> 1`. `apply_draft` (contracts) skips `PROTECTED_PATHS` and unresolved changes, and
  `ConfigExtraction` has no field for trust, autonomy, rate limit, disclosure or discounts.
- Owner gate on every entry point, fail closed (`service.py:56-60, 154, 279, 385`).
- Owner-facing text is built in code. LLM `question` text is dropped (`extract.py` header,
  `draft.py:82-87`). Names are cleaned to one redacted printable line of up to 60 chars (`extract.py:24-33`).
  The earlier review's B1 and B2 are fixed (`service.py:318-324` checks for the newest pending draft).
- Partial updates merge by key (service name, weekday, scalar). Price-only answers keep duration and
  aliases (`draft.py:118-123`).
- Low-confidence or missing values become questions, and approve is refused while anything is
  unresolved (`service.py:362-367`).
- Invalid or raising LLM output becomes `ConfigExtraction.unclear()` (`service.py:119-123`).
- Model names come from env (`core/openai_client.py:31,50`, unchanged). No secrets. Transcripts are
  inspected, redacted and truncated before the prompt and the audit (`service.py:184-187`).
- Audit rows cover every branch. Media is allow-listed by type and size, with at most 3 images or 1 audio.
- A failed apply restores the old config (`apply.py:67-75`).

### BLOCKING

**B1. Undo and the Store seed can rewrite or freeze protected fields.**
`src/backoffice/onboarding/apply.py:94-95` restores the whole `last.before`, including `trust`,
`autonomy`, `email_rate_limit_per_hour`, `ai_disclosure` and `demo_mode`.
`src/backoffice/store/config_loader.py:21-28` makes the Store win over the yaml/env after the first start.
Together they mean:
- Edits to the autonomy rules in the yaml, and master's `OWNER_WHATSAPP` env override
  (`config_loader.py` on master, line 15), are silently ignored after the first boot.
- An undo can bring back an old owner number or old autonomy rules.

This is a config write of protected fields that no draft went through (rule 14).

Fix:
- In `load_or_seed_config`, take only the editable paths (`services`, `hours`, `buffer_minutes`,
  `appointment_minutes`, `follow_ups`) from the Store, and take everything else from `load_config()`
  (yaml plus env).
- In `undo`, copy only the non-`PROTECTED_PATHS` keys of `last.before` onto the current config, then validate.
- Add one test for each.

Owners: runtime-builder (config_loader) and core-builder (apply).

**B2. An answer to a question can't resolve the draft (spec §3a demo flow).**
`src/backoffice/onboarding/prompts.py:47-54` gives the extractor the live config but not the open
draft or the questions the code asked. Example: the bot asks "What is the price for 'Retouch'?" and the
owner answers "5,000". The real model has no service name to attach the number to, so `build_changes`
returns nothing. The answer then becomes `handled=False` and falls to M2's help text, and the draft
stays stuck until the 3-round discard.

Tests don't catch this because `FakeLLM` is scripted with `ServiceDraft(name=...)`
(`tests/test_m3_onboarding.py:210`).

Fix: in `_owner_message`, when `pending_draft` exists, pass `render_questions(...)` (code-built text, so
safe) into `extraction_user` as an `OPEN_QUESTIONS` block, and tell the model to put the answer on the
named service or day. Owner: core-builder.

### NIT
- `extract.py:47-51`: a price of 0 is accepted as a real price. Ask about it, the same as a price below 0.
- `apply.py:62-66`: if `decide_approval` fails after `add_config_version`, there is a version row for a
  reverted config. That is harmless (undo would be a no-op), but log it.
- The owner text layout is M3's own (`draft.py:68-74`, `service.py` strings), not master's
  `core/owner_text.py` (`*#7 ...*`, emoji heads, `esc`). The grammar is the same `"<id> 1/2/3"`, so this is
  cosmetic. Restyle it through `owner_text` later.
- The Store keeps the config as JSON in kv. Spec §3a says "stored as YAML underneath". This is acceptable
  because `config/` is architect-owned. Note it in SAFETY.md/AGENT.md.
- `service.py:345-350`: "N 2" asks "what should I change?" and ignores any text after it. Master's
  grammar already captures `extra`, so the router should pass that text as the next onboarding message.

## 2. Fit with master: missing wiring

Master's routing: `app.py` checks the signature, then the owner number, then
`background(_handle_owner)`, which calls `deliver_queue` and then `core/owner_commands.handle_owner_message`.
That router lives in **core/**, so most of the M3 dispatch goes there, not in app.py.

| # | Wiring | Folder |
| --- | --- | --- |
| W1 | `parse_inbound` sets `message_id=form.get("MessageSid","")` (field from the M3 contract). Media bytes and types already work (`twilio_whatsapp.py:100-114`). | channels/ (integrations-builder) |
| W2 | In `owner_commands._handle`, after pause/resume: media present → `onboarding.handle_owner_message`. `undo` regex → `handle_undo`. `"<id> <1-3>"` with `ap.kind=="config_draft"` → `handle_approval_reply` (dispatch before the `decision != "pending"` check, so a superseded draft gets the M3 redirect). If `choice 2` has extra text, feed it as the next onboarding message. Otherwise, free text → onboarding first, and `help_text` only if `handled is False`. Remove `OT.unsupported` for config drafts. | core/ (core-builder) |
| W3 | Live config refresh: master's pipeline, decide, act, approvals and selfcheck all read `tools.config` (`pipeline.py:39,172`, `decide.py:43`, `approvals.py:31,89,119`, `selfcheck.py:18`), and `build_toolbox` loads it once from yaml (`app.py:143-145`). After `result.applied`, the router must set `tools.config = result.config` (Toolbox is a mutable dataclass). Without this, the next booking uses the old prices and the M3 demo fails. | core/ (in the router, W2) |
| W4 | `build_toolbox` uses `load_or_seed_config(store)` (with the B1 overlay) instead of `load_config()`, so a restart keeps approved prices. `scheduler/poll.py` uses the same toolbox, so no separate config source is needed. | app.py + store/ (runtime-builder) |
| W5 | Monitor: pending `config_draft` rows already show up in the pending approvals table, so nothing is required. | none |

The 24h queue is already used, because onboarding replies go through `tools.owner.send_to_owner`.
Pause: onboarding ignores the pause flag, the same way master's owner commands do. No customer effect.

## 3. Contract changes
- `Store.get_config/save_config/get_config_version` (`contracts/db.py`) and
  `OwnerInbound.message_id: str = ""` (`contracts/tools.py`) are additive with defaults.
- No overlap with master's `Thread.offered_slots/offered_service`, `MailMessage.from_me` or
  `MailClient.get_thread`, which sit in different hunks. Git auto-merges both contract files.
- Sound. Only `SqliteStore` implements `Store`. Master's fakes use the real `SqliteStore(":memory:")`,
  so nothing else has to implement the new methods.

## 4. Test conflicts (both sides are additive)
- `tests/fakes.py` `FakeLLM.__init__/complete`: master added `self.systems` and records `system`. M3
  added the `transcript` kwarg, `seen_images`, `transcribed` and list queues. **Resolve:** keep the
  union in one `__init__`/`complete`: record `systems`, `seen_images` and the queue logic, plus M3's
  `transcribe`. Keep everything master appended below it (Twilio fakes, `get_thread`, `multi_day`).
- `tests/test_store.py`: both appended tests at the end of the file. **Resolve:** keep both sets, and
  use M3's import line `from fakes import NOW, load_cfg`. M3's
  `test_load_or_seed_config...` compares against `load_cfg()`, and that still holds with master's env
  override because the test doesn't set `OWNER_WHATSAPP`.

## 5. Recommendation and follow-ups
Merge origin/m3 into master. Resolve the 2 test files as above, then run the full suite. Then:
- core-builder: B1 (undo part), B2, W2 + W3 (router in `core/owner_commands.py`), plus one
  webhook-level test: owner text "Braids 16000 2 hours", then `"<id> 1"`, then a booking email is priced 16,000.
- runtime-builder: B1 (seed overlay in `store/config_loader.py`), W4 (`app.py build_toolbox`).
- integrations-builder: W1 (`MessageSid` in `parse_inbound`).
- tester: an e2e test through `post_signed` for text, photo and voice → draft → approve → next booking
  price. Reconcile the fakes.py merge.

---

# Round 2: merged m3-merge

Scope: m3-merge (master + merge 7cd394f) plus uncommitted fixes for round 1 (B1, B2, W1-W4, price <= 0).
Test run: `PYTHONPATH="src;." python -m pytest -q` gives **311 passed**.

## Status of round-1 items
- B1, seed half: **closed**. `store/config_loader.py:27-40` takes only `SETUP_FIELDS` from the Store and
  everything else from yaml plus env. Tests: `test_m3_merge_wiring.py:53-99`.
- B1, undo half: **closed in the Store** (`onboarding/apply.py:98-100`). The running process still has a
  gap, see R2-B1.
- B2: **closed**. The OPEN_DRAFT block is built in code from `render_summary`/`render_questions`
  (`service.py:116-126`) and labelled as system text (`prompts.py:53-55`). The schema still has no
  protected fields, and `apply_draft` skips `PROTECTED_PATHS`. Names are cleaned to 60 chars.
- W1: **correct**. `MessageSid` is limited to ASCII alphanumerics, 64 chars (`twilio_whatsapp.py:113`).
- W2: **correct**.
  - Pause/resume still runs first. Media goes to onboarding. "undo" is handled. Config-draft ids are
    dispatched before the stale check. "<id> 2 text" is sent on as a correction with a `:edit` message id.
  - The action-approval path, help, holding replies and offered slots are unchanged
    (`owner_commands.py:98-135`). `test_booking_approval_and_pause_resume_unchanged` covers this.
  - Only the owner reaches onboarding. `app.py:118` drops non-owners before the background task, and
    onboarding checks `is_owner` again, failing closed (`service.py:56-60`).
- W3: **partial**, see R2-B1. Same-object question: `main()` builds one Toolbox and
  `build_toolbox` stores it in the global `_tools`, so `get_toolbox()` in the webhook returns the same
  object the poll loop uses (`app.py:149-169`). Setting `tools.config` is visible to the poll loop and
  the scheduler.
- W4: **correct** (`app.py:146-147`).
- Price <= 0 now becomes a question (`extract.py:48`). Test at `test_m3_merge_wiring.py:134`.
- Removed "not supported" assertion: **not weakened**. It now asserts that the config is unchanged,
  that there is no version row and that no email was sent (`test_m2_owner_commands.py:132-134`).
- `test_m3_onboarding.py:305-317`: when the LLM output for typed text is invalid, the message now goes
  to M2's help text (`handled=False`) instead of a "couldn't read" reply. Nothing is written either way.
  The media case keeps the resend reply. Acceptable.

## BLOCKING

**R2-B1. After an approve or undo, the live `tools.config` takes protected fields from the stale
Store copy (rule 14; the runtime half of round-1 B1).**
- `onboarding/apply.py:25-31`: `current_config()` returns `store.get_config()`, the whole stored
  config from first boot, with first-boot `trust`, `autonomy`, `ai_disclosure`, `signature`, rate limit
  and `demo_mode`.
- `approve` (`apply.py:60-65`) and `undo` (`apply.py:87-100`) build on that copy.
- The router then sets `tools.config = res.config` (`core/owner_commands.py:63-64`).

The effect: if the yaml or env changed after the first boot (for example the autonomy rules,
`owner_email_domains`/`known_contacts` used by `decide.py:45`, or the disclosure used in
`scheduling.py:122-162`), the first owner approve silently reverts the running pipeline to the old
values until the next restart. That is a change to protected fields that no draft went through.
`test_undo_restores_setup_fields_only_and_refreshes_tools_config` misses it because the test saves
`cur` into the Store first, so the stored and live protected fields are identical.

Fix (core-builder, `onboarding/apply.py`): overlay the Store onto the live config instead of
returning the Store copy as is.
```python
def current_config(tools):
    try:
        stored = tools.store.get_config()
    except Exception:
        stored = None
    if stored is None:
        return tools.config
    return tools.config.model_copy(update={f: getattr(stored, f) for f in SETUP_FIELDS})
```
Test (tester): save a stored copy whose `ai_disclosure` and `autonomy` differ from `tb.config`. Approve
a draft, then check that `tb.config.ai_disclosure` and `tb.config.autonomy` are unchanged and that the
price is updated.

## NIT
- `store/config_loader.py:10` imports `onboarding.apply.SETUP_FIELDS`. That makes store/ depend on
  onboarding/ (circular-import risk). `SETUP_FIELDS` belongs next to `PROTECTED_PATHS` in
  `contracts/config.py` (architect).
- Owner text that is not a command now costs one LLM extraction call per message
  (`owner_commands.py:79`). Casual chat can at most create a *draft*, which still needs "<id> 1", so
  this is acceptable for the demo. If cost matters, add a cheap pre-filter (a digit, or a word like
  price/hour/open/close) later.
- `owner_commands.py:15`: a bare answer like "5000 2 hours" matches the approval grammar
  (id 5000, choice 2), so the owner gets "no such approval" instead of a draft correction.
  Fix: when `get_approval(aid)` is None and a config draft is pending, send the text to
  `onboarding.handle_owner_message`.
- `owner_commands.py:19`: `_LOCK =threading.Lock()` is missing a space.
- `onboarding/service.py:221`: `unreadable = kind != "text"` makes the `ConfigExtraction.unclear()`
  comparison dead code. That is fine, but the comment on line 222 should also say "or the LLM failed".

## Recommendation
Merge to master after the one-line fix for R2-B1 and its test. Everything else is safe to merge as is.

---

# Round 3

Scope: the R2-B1 fix (`onboarding/apply.py`) plus another pass over the whole uncommitted diff against HEAD.
pytest (`PYTHONPATH="src;."`): **312 passed**.

## R2-B1: CLOSED
- `onboarding/apply.py:25-33`: `current_config()` now takes protected fields from the live `tools.config`
  and only `SETUP_FIELDS` from the Store. I checked every caller:
  - `approve` (apply.py:62)
  - `undo` (apply.py:89)
  - draft extraction and summary (service.py:187)
  - the approval reply (service.py:365)

  All of them now read the merged config. The only other `store.get_config()` caller is
  `store/config_loader.py:30`, which merges the same way at startup (yaml/env own everything else).
- `undo` (apply.py:100-102) starts from the merged config and takes only `SETUP_FIELDS` from
  `last.before`. Older version snapshots that still hold stale protected fields can no longer restore them.
- What gets saved to the Store is the merged config, so the Store copy and `tools.config` match after
  approve and after undo. `owner_commands.py:64` sets `tools.config` from `res.config`.
- The new test would fail against the old code. `stale` really differs from `live`: the disclosure
  string is changed, along with the rate limit, trust domains and contacts, and `acts_alone`. In the
  old code, `current_config` returned `stale`, `apply_draft(stale)` kept the stale protected fields,
  and both `save_config` and `tools.config` would then fail the `prot` asserts at
  test_m3_merge_wiring.py:269.

## New findings
None BLOCKING. Nothing else changed in the diff since Round 2. The Round 2 NITs still apply:
- move `SETUP_FIELDS` to `contracts/config.py` (store importing onboarding)
- the `_LOCK =` spacing
- "5000 2 hours" is parsed as an approval id
- the comment at service.py:221

## Recommendation
Merge `m3-merge` to master. The NITs can wait until after the merge.
