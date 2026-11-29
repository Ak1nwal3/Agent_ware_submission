# Review: M2b live-demo fixes

Plan: docs/plans/m2b-live-fixes.md (26 criteria). Scope: the M2b changes only (M2 files are also uncommitted and were reviewed in m2-owner-loop.md).
Test run: `PYTHONPATH="src;." python -m pytest -q` -> **217 passed**, 1 warning (starlette deprecation). All 26 criteria have a test in tests/test_m2b_live_fixes.py.

Result: **0 BLOCKING, 4 NIT.**

## Safety checklist

- Pipeline order: the clarify path is computed inside `decide` (step 2), then goes through `self_check` and `check_send` (pause, rate limit, disclosure) in pipeline.py as before. No new shortcut. OK.
- Clarify never adds a FORCE_OWNER flag (`need_time` is separate from `fl`), so `gate()` still runs and still forces flagged items to the owner. Past dates (`s.date() < today`, or explicit time `<= now`) still add `invalid_date`. OK.
- Clarify templates (`scheduling.render_time_question`) are fixed text with the service name, weekday and slot times only. No price can appear; slots are filtered to the same local day, `> now` and `in_hours`. Calendar errors fall to template D. OK.
- Thread history (pipeline.py `_history`): only current-sender and `from_me` messages, current message dropped, each text through `inspect_untrusted` then `redact_secrets`, capped 600/msg, 5 msgs, 2500 total; injection flags merged into item flags (forces owner via gate). History is JSON in the user prompt only; system prompts carry only the static `_HIST` instruction. Recipient stays `item.sender`. `get_thread` failure -> empty history + `history_unavailable` audit row. OK (rules 3, 10, B2).
- `get_thread`: read-only (threads.get + messages.get), no delete/trash; `GuardedMail.get_thread` forwards without pause check, as planned. Fake implements it. OK (rule 4).
- owner_text: price only from `cfg.find_service(...).price`; `Extraction.quoted_price` never rendered. All untrusted fields (sender, service, summary, snippet, reason, holding reason) go through `esc()` (one line, `* _ ~ \`` stripped, Cf chars stripped, secrets redacted, canary masked, truncated), so an email cannot create a new option line or bold text in the approval request. Options footer is built from code. Bounded fields keep the message well under 1200 chars. OK (rules 2, 3, 13).
- Owner command grammar unchanged; non-owner still silent (test 24). OK (rule 9).
- tests/test_m1_safety.py 404 change: not weakened in substance. It still asserts the key never appears in audit or alerts, the exception text (`model sk-`) never reaches the owner, and the body never reaches the audit log. The only relaxation is the plan-approved single quoted snippet <= 140 chars in the owner message, and it asserts the body appears nowhere else. Acceptable.
- test_m1_pipeline.py outside-hours change matches the plan behaviour table (past -> owner, future outside hours -> clarify, no event). OK.
- No secrets in code, fixtures or logs found in the diff. No .env reads.

## Findings

1. NIT - src/backoffice/core/act.py:94, 97, 108, 111, 123, 141, 144 and src/backoffice/core/pipeline.py:27 - `Ctx.alert` detail embeds `it.sender` unescaped; `OT.alert` only applies `safe_text`. `parseaddr` cannot yield a newline, so a sender cannot forge a separate "<id> 1" line (checked: folded quoted local parts collapse to a bare local part), but a quoted local part like `"*12 1* Approve"@evil.com` passes through and renders as bold text in an alert. Not exploitable to run a command (owner still types it, and alerts carry no option footer). Fix: wrap the sender with `OT.esc(it.sender, 80)` at those call sites (or add a `sender` argument to `Ctx.alert` that is escaped).

2. NIT - src/backoffice/core/owner_text.py:31-32 / 85 - for a day-only request that still goes to the owner (e.g. day-only + price_mismatch), `When:` shows `Mon 30 Nov, 00:00`, and Approve then books the first free slot of that day via `choose_slot` (still self-checked for slot free). Owner may read 00:00 literally. Fix: in `fmt_when`, if local time is 00:00 render `Mon 30 Nov (no time given, first free slot)`.

3. NIT - src/backoffice/core/decide.py:78 - the day-only convention depends on the extractor returning 00:00 in the business timezone. If the model returns `...T00:00Z` for Africa/Lagos it becomes 01:00 local and the customer reads "01:00 is outside our opening hours." Harmless (still a clarify, no booking), but odd text. Fix (optional): also treat `requested_start` whose UTC or local time is 00:00 as day-only, or keep as is and rely on the prompt.

4. NIT - src/backoffice/core/pipeline.py:161-163 - per-message cap is applied after `redact_secrets`, so a `[redacted]` marker can be cut mid-token at char 600. No leak (secret already replaced). Skip or ignore.

## Not checked

- Live Gmail `threads.get(format="minimal")` response shape (tested only with a mocked service).
- M2-only files (twilio_whatsapp.py, app.py webhook, holding reply) beyond what M2b touched.
