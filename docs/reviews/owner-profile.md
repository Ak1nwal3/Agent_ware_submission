# Review: owner-profile (WhatsApp "profile" command)

Scope: uncommitted diff in `src/backoffice/core/owner_text.py`, `src/backoffice/core/owner_commands.py`,
`tests/test_owner_profile.py`, `tests/test_m2b_live_fixes.py`. Rules checked: 9, 10, 13 (plus 2, 3, 12, 14, the 24h window).

Result: **0 BLOCKING, 3 NIT**. pytest: 325 passed.

## Safety checklist
- Owner only (rule 9): the handler sits behind the same webhook owner-number and signature check as every other owner command. The signed non-owner test confirms that nothing is sent and no `owner_profile` row is written. OK.
- Secrets and leaks (rule 13): the owner number is masked to the last 3 digits. The reply never prints `trust.known_contacts`, `owner_email_domains`, autonomy, rate limits or tokens. The business contact email, phone and address are the owner's own public business details, sent to the owner. Acceptable. OK.
- Prices (rule 2): the reply reads `cfg.services[*].price` and `cfg.currency` from the live `tools.config`. The test confirms it reflects an approved draft and keeps the other services. OK.
- Escaping: the name, assistant, contact, timezone, service names and aliases all pass through `esc()`, and the markup test covers this. OK.
- Audit (rule 10): one `owner_profile` row is written through `audit()` with `tool="owner.send"`. OK.
- Send path and 24h window: replies go through `_say` and then `tools.owner.send_to_owner`, the same path every other owner reply uses. No new drop path. Read-only, so the pause flag does not apply (consistent with the module docstring). OK.
- Routing: the regex is anchored and fullmatch-like, so it does not collide with `<id> 1/2/3`, pause/resume, help or undo. With media attached, the message goes to onboarding (tested). "profile please" goes to onboarding/help (tested). M3 is intact.
- No delete, no payment, no config write, no LLM call. OK.

## NITs
1. NIT `src/backoffice/core/owner_text.py:152-158`: one line longer than `_CAP` is not split, so a part can exceed 1200 characters. Today the only unbounded line is a day of hours with many ranges (`r.open`/`r.close` are not truncated). That line is still well under Twilio's 1600 limit in practice. Fix if wanted: `line = line[:_CAP]` before the length check.
2. NIT `src/backoffice/core/owner_text.py:145-146`: `cfg.currency`, `r.open` and `r.close` are not passed through `esc()`. They are schema-validated config values, so the risk is low. Fix: wrap them in `esc(..., 10)` for consistency.
3. NIT `src/backoffice/core/owner_commands.py:61`: `_PROFILE` uses `[\W_]*` at both ends, so input like `"***prices***"` or `"-- services --"` also matches. This is harmless because the command is read-only. No change needed.
