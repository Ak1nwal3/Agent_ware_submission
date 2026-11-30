# Review: owner-menu (greeting / commands / pending split)

Scope: uncommitted diff on master in `src/backoffice/core/owner_commands.py`, `src/backoffice/core/owner_text.py`,
6 updated tests, new `tests/test_owner_menu.py`. Checked against AGENTS.md rules 3, 9, 10, 13 and the always-check list.

Result: **0 BLOCKING, 4 NIT.** `python -m pytest -q` with PYTHONPATH `src;.`: 342 passed.

## Checked, OK
- Owner only: the new branches live inside `core.owner_commands._handle`, which is reached only after the webhook's
  signature and owner-number checks. `test_non_owner_gets_nothing` covers this through the signed webhook.
- No LLM and no draft: greeting, commands and pending return before onboarding is imported. Media skips them,
  so a photo captioned "hi" still goes to onboarding (tested).
- Audit (rule 10): `owner_greeting`, `owner_commands_list` and `owner_pending` rows are written. Unknown text still writes `owner_help`.
- Untrusted text (rule 3): sender, service name, action_proposed, the first line of the draft summary and the echoed unknown text all pass
  through `esc()`. That strips markup, newlines and Cf chars, applies `safe_text` redaction and caps the length (unknown text: 40 chars).
- Prices (rule 2): the pending list shows the price only through `cfg.find_service(...).price`. Payload `price` or
  `claimed_price` is never shown (tested). A service not on the list is shown as "(not on your price list)".
- Approval ids: each block holds its own `#id` header and its own `id 1/2/3` reply line. Blocks are never cut across
  messages, and they are sorted oldest first with id as the tie-break. The 30-item split test checks that blocks stay whole.
  For picked-slot approvals, "When" comes from `requested_start`, which act.py sets to the picked slot. That is correct.
- Regex collisions: all three patterns are anchored single-word (or "good morning") with only `[\W_]*` padding.
  "open 9 to 6 on Sunday", "open sundays", "help me add braids", "tasks: braids 15k", "hi there" and "12 1" do not match.
  pause/resume and profile are matched earlier. Undo and `<id> n` don't match the new patterns.
- Old tests are not weakened. "hi" moved out of the unrecognised parametrize into `test_greeting_changes_nothing`, which
  keeps the same no-side-effect assertions. Help and "?" keep their own assertions in test_23.
- No secrets: the greeting and commands text use only business_name and assistant_name.

## NIT
1. `src/backoffice/core/owner_commands.py:21`: a bare "open" or "open?" now always shows the pending list. It never reaches
   onboarding, even when an open draft has just asked "What are the opening hours for SUN? ...". This is harmless because it writes nothing and
   "open" with no times is not a usable answer. Fix (optional): drop the `open` alias, or keep it and accept the trade-off.
2. `tests/test_owner_menu.py`: there is no regression test that M3 setup text containing an alias word reaches onboarding.
   Fix: add a parametrized test. "open 9 to 6 on Sunday" and "help me add braids 15k" should produce a draft, or at least
   `fake_llm.seen` should be non-empty, and no `owner_pending` row should be written.
3. `src/backoffice/core/owner_text.py:196`: sorting on `created_at.isoformat()` misorders rows if tz offsets ever mix.
   Fix: `key=lambda a: (a.created_at, a.id or 0)`. Datetimes compare directly when they share the same awareness.
4. `src/backoffice/core/owner_text.py:172`: `from datetime import datetime` runs inside the per-task loop.
   Fix: move it to the module imports.
