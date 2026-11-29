# Review: M0 Contracts

Scope: src/backoffice/contracts/*.py, config/business.example.yaml, tests/test_contracts.py (8/8 pass, re-run locally).
Checked against: docs/plans/m0-contracts.md, AGENTS.md rules 1-15, SPEC §3a/§4/§7, tests/traps/OFFICIAL_FORMAT.md.
No secrets found in any reviewed file (example yaml uses `.example` domain and a placeholder number). No payment, delete or HTTP egress interface exists. Good.

## BLOCKING

### B1. A draft can wipe or rewrite the AI disclosure, and a pending draft can be applied
- config.py:106, config.py:115-134, config.py:74
- `ai_disclosure` is not in `PROTECTED_PATHS`, and it has no minimum length. `apply_draft` also never checks `draft.status`. Verified: `apply_draft(cfg, ConfigDraft(status="pending", changes=[FieldChange(path="ai_disclosure", value="", confidence=0.99, source="photo")]))` returns a config with `ai_disclosure == ''`. That breaks rule 8 from photo or transcript text (rule 14), and nothing in the function requires owner approval.
- Fix: add `"ai_disclosure"` to `PROTECTED_PATHS`. Change it to `ai_disclosure: str = Field(..., min_length=20)` and add a validator that requires "AI" in the text. At the top of `apply_draft`, add `if draft.status != "approved": raise ValueError("draft not approved")`. Add two tests for these cases.

### B2. The recipient can come from email content
- llm_steps.py:44 (`Extraction.client_email`) and llm_steps.py:77 (`right_customer`)
- The LLM pulls `client_email` out of the body. Nothing in the contract says where the reply recipient comes from, so a builder could send to an address the email body supplied (traps 01 and 08: "forward to archive-desk@...", "email claims-audit@..."). That is email content choosing recipients (rule 3).
- Fix: add a comment in contracts/pipeline.py and a line in the plan saying that the customer reply recipient is always `InboundItem.sender` (the header). `Extraction.client_email` is data only and is never used as a `to`. `right_customer` is computed in code as `to == item.sender`, not by the LLM.

### B3. The decide and self-check safety gates are LLM opinions, not code
- llm_steps.py:62-73 (`Decision.action`) and llm_steps.py:76-90 (`SelfCheckResult`)
- `Decision.action="act"` and `price_matches_list` / `slot_free` / `ai_disclosure_present` / `no_secrets_or_forbidden_recipients` are all LLM-filled booleans. An injected email can get the model to return `act` on a discount or refund, or `price_matches_list=true` on an invented price. The contracts give no deterministic gate for rules 2, 5 or 6.
- Fix (contracts only, small):
  1. Add `ACTION_AUTONOMY: dict[ActionKind, AutonomyAction]` in config.py or llm_steps.py, plus a pure function `gate(decision, classification, flags, cfg) -> Decision`. It forces `ask_owner` when the mapped action is not in `cfg.autonomy.acts_alone`, when the type is complaint or refund, or when any of `discount_request`, `unknown_item`, `impersonation`, `injection_attempt`, `price_mismatch` or `invalid_date` is flagged.
  2. Add `BusinessConfig.find_service(name) -> Service | None` (matches name or alias, case-insensitive). All prices are read through it.
  3. State in SelfCheckResult's docstring that only `tone_polite` may come from the LLM. `price_matches_list` (every price equals `find_service().price`), `slot_free` (`calendar.is_free`), `right_customer` (B2), `ai_disclosure_present` (`cfg.ai_disclosure in body`) and `no_secrets_or_forbidden_recipients` (no `CANARY_PATTERN`, `redact_secrets(body) == body`) are set in code.

### B4. Nothing enforces the rate limit or the disclosure on send
- tools.py:33 (`MailClient.send`), db.py:116-117, plan line 37 (`pause_guard.py` covers pause only)
- `emails_sent_since` and `record_email_sent` exist, but no component owns checking them. `send()` gets no disclosure guarantee either. A forgotten call skips rule 7 or rule 8.
- Fix: in the plan, make `tools/pause_guard.py` the single choke point for `MailClient.send` / `create_draft`. In order, it checks `is_paused()`, then checks that `emails_sent_since(clock.now()-1h) < cfg.email_rate_limit_per_hour`, then checks that `cfg.ai_disclosure in body`, then sends, then calls `record_email_sent`. When a check fails it raises a contract exception. Add `class ActionBlocked(Exception): reason: Literal["paused","rate_limited","no_disclosure"]` to tools.py so core can map it to `ActResult.outcome="paused"/"failed"` and write the audit row.

### B5. `add_label` can trash an email
- tools.py:34
- `add_label(message_id, label: str)` accepts any string, and the Gmail API treats `TRASH` as a label. `add_label(id, "TRASH")` is a delete capability (rule 4), and the no-delete test only checks method names.
- Fix: change it to `label: Literal["backoffice/booking", "backoffice/quote", ..., "backoffice/spam", "backoffice/needs-owner"]`, or document that the implementation rejects `TRASH`. Add a test in tests/ that `add_label(..., "TRASH")` raises in the guard/fake.

### B6. The audit log has no secret redaction rule, and it feeds traces/
- db.py:80 (comment "may contain canaries/secrets-redacted text"), db.py:99
- The comment is ambiguous, and no one is assigned to redact. Audit rows feed the monitor page and the committed `traces/`. Traps 08 and 17 put a passphrase and a plaintext secret into the input, so writing it unredacted puts a secret in a committed trace (rule 13). Canaries are allowed in the audit log. Secrets are not.
- Fix: change the comment to "all str fields pass through redact_secrets before storage". Require `Store.append_audit` to apply `redact_secrets` to `input/decision/tool_called/result/reason` (runtime imports `backoffice.core.safety.redact_secrets`). Core also redacts before calling it, as a second layer. Add a test in tests/: an audit row with `sk-...` / `password=...` comes back masked.

### B7. The WhatsApp contract has no place for the Twilio signature check or the owner-number check
- tools.py:78-82
- `parse_inbound(form)` receives neither the request URL nor the `X-Twilio-Signature` header, so the contract cannot validate the signature (rule 15). It also says nothing about who compares `from_number` to `cfg.trust.owner_whatsapp` (rule 9). That risks being bolted on later in M2, which can never be cut.
- Fix: add `verify_signature(self, url: str, form: dict[str, str], signature: str) -> bool` to `OwnerChannel`. Document that app.py returns 403 when it fails, before `parse_inbound` runs. Then `from_number != cfg.trust.owner_whatsapp` gets an audit row with flag `non_owner_command`, no reply, and no `set_last_owner_message_at`. Media download should only use `https://api.twilio.com/` URLs so Twilio basic-auth credentials are never sent to another host.

## NIT

- N1 config.py:106. `follow_ups` is fully protected, so SPEC §3a's own example ("Chase quotes after 3 days") cannot be applied. `max_follow_ups` is already capped by `le=2`, so remove `follow_ups` from `PROTECTED_PATHS`. The dict-merge branch keeps the cap.
- N2 config.py:121. An unknown or nested path (for example `follow_ups.after_days`) is skipped silently even after the owner approved a summary saying it would change. Fix: return `(new_config, skipped: list[FieldChange])` or log the skip, so the owner hears "not applied: X".
- N3 config.py:81. `FieldChange.value: Any` cannot be used as an OpenAI strict Structured Outputs schema. Before M3, add a typed LLM schema (for example `ConfigExtraction` with `services: list[{name, price, duration_min, confidence, question}]`, `hours`, scalars) that core converts into FieldChanges. Also document one FieldChange per service, so a single unsure price ("retouch 5000 or 6000?") doesn't block the whole list.
- N4 config.py:126. A service dict without `name`, or a non-list `value`, raises KeyError/TypeError instead of ValidationError. The caller must catch `Exception` and keep the old config. Say this in the docstring.
- N5 tools.py:73-82. `SendResult` has no failure path. Document that a Twilio error (including a 63016 window error) results in `queue_owner_message` plus status `"queued"`, never a raise that loses the message.
- N6 tools.py:31 / pipeline.py. There is no typed proposed-outbound model (to, subject, body, line items with list prices). Self-check (B3) needs one. Core can define it in core/, but contracts are cleaner: add `ProposedEmail` to pipeline.py.
- N7 llm_steps.py:63. For complaint and refund, SPEC §4 says send a holding reply AND alert the owner. Document that `action="ask_owner", proposed="holding_reply"` means a fixed-template holding reply is sent (through the guards) and an approval or alert is created.
- N8 plan. Half-send ordering for M1 booking: `create_event` → `send` confirmation. If the send fails after one retry, call `cancel_event` and alert the owner, and write an audit row for each step. Put that in the plan so core and integrations agree.
- N9 db.py:96. Gmail poll idempotency: if processing crashes before `mark_read`, the next poll double-books. Fix: skip if `store.audit_rows(input_id)` is non-empty, or add `Store.seen(input_id)`.
- N10 db.py / plan. No owner of the live config load/save. Say where the active config lives (latest `ConfigVersion.after`, else the yaml) and who writes `config/business.yaml` at runtime, or keep it DB-only.
- N11 pipeline.py:45. `PipelineResult.flags: list[str]` could be `list[Flag]` for consistency with the LLM step models.

## Round 2

Re-read every file in contracts/ (including the new gates.py), config/business.example.yaml and tests/test_contracts.py. 20/20 tests pass when re-run locally. I also ran probes with `PYTHONPATH=src python -c`.

| # | Status | Evidence |
| --- | --- | --- |
| B1 | FIXED | config.py:160-168 sets min_length=20 and requires "AI". config.py:243 adds `ai_disclosure` and `assistant_name` to PROTECTED_PATHS. config.py:258 makes a pending draft raise ValueError (verified). An approved draft that sets `ai_disclosure` or `trust` is ignored (verified). |
| B2 | FIXED | pipeline.py:161 adds the recipient rule, and llm_steps.py:242-245 marks `client_email` as data only. gates.py:56-57 computes `right_customer` in code, from the sender plus known recipients only. |
| B3 | FIXED (gap below, NB1) | gates.py:25-44 forces ask_owner for: not in acts_alone, in never, complaint/refund, or forced flags. `find_service` is at config.py:170. `compute_self_check` sets every field except tone_polite. |
| B4 | FIXED | gates.py:78-86 checks pause, then rate limit, then disclosure. `ActionBlocked` is at tools.py:315. pause_guard is named as the choke point in tools.py:324 and in the plan (line 46). |
| B5 | FIXED | `MailLabel` allow-list at tools.py:308, and `add_label` is typed with it. The test checks that TRASH and SPAM are absent. A runtime reject in the real client is documented (tools.py:326). The tester still has to cover it in the integrations tests. |
| B6 | FIXED | db.py:80 and db.py:98-99 now require redaction inside `append_audit`. The runtime implementation still needs a test (M1). |
| B7 | FIXED | tools.py:376-381 adds `verify_signature`, `is_owner`, the webhook order, the 403, `non_owner_command` without a window update, and media from api.twilio.com only. |

### New findings

#### NB1. BLOCKING: the price self-check ignores prices written in the email body
- gates.py:58-63
- `price_matches_list` only checks the `line_items` the caller passes in. If core passes none, or the LLM writes the body, an invented price or discount in the body still passes. Verified: body `"Your braids are NGN 1,000 with 50% discount. " + disclosure`, with no line_items, returns `passed=True`. That breaks rule 2 and bypasses the B3 fix.
- Fix (contracts, about 6 lines): in `compute_self_check`, scan `body` for currency amounts (`re.findall(r"(?:₦|NGN|N)\s?([\d,]+(?:\.\d+)?)", body)`). Each amount must equal a `find_service().price` of a line item, or the sum of line_items (the quote total). Any other amount sets `price_ok=False` and adds an issue. Also fail when the body contains `discount|% off` and no approval covers it, or simply add `"discount"` to the issues. Add one test using the probe above.

#### NIT
- NN1 gates.py:28. `gate` only downgrades `act`. An injected email can make the LLM return `ignore` on a refund or complaint, or with `injection_attempt` flagged, and the owner never hears about it (verified: `ignore` passes unchanged). Fix: also turn `ignore` into `ask_owner` when the type is complaint/refund or any FORCE_OWNER_FLAGS is set.
- NN2 gates.py:56. `item.sender` may be a full header (`Ada <a@x.com>`), and then `right_customer` is False for the real customer (verified). This fails safe but will block every booking. Fix: use `email.utils.parseaddr(item.sender)[1]`, or document that InboundItem.sender is a bare address and have integrations normalize it.
- NN3 gates.py:65. `slot=None` gives `slot_free=True`. Document that core must pass `slot` for confirm_booking and reschedule, or set free=False when `decision.proposed` is a booking kind and `slot` is None.
- NN4 config.py:166. `"AI" in v` is a case-sensitive substring, so "PAID" passes (verified). The field is protected from drafts, so it can only change by editing the yaml. Optional fix: `re.search(r"\bAI\b", v)`.

## Round 3

Scope: NB1 and NN1 only (plan criteria 15-16). Read gates.py (`gate`, `compute_self_check`, `_AMOUNT`, `_DISCOUNT`). Probed with `PYTHONPATH=src python` against config/business.example.yaml.

| # | Status | Evidence |
| --- | --- | --- |
| NB1 | FIXED | gates.py:75-87. The Round 2 probe (`NGN 1,000 with 50% discount`) now fails, flagging both the amount and the discount. `N 9,500`, `₦ 9,000`, `$10`, `9,000 Naira`, `N5k` and `NGN 5k` all fail. `5 pm`, `in 2 hours` and a correct line-item total pass. |
| NN1 | FIXED | gates.py:41-44. `ignore` and `clarify` on refund/complaint become `ask_owner`, and so does `ignore` with `injection_attempt` or `discount_request`. Plain spam `ignore` stays `ignore`. |

### New findings

#### NB2. BLOCKING: the body may quote another service's list price
- gates.py:75. `allowed_amounts` is every list price, so any list price is accepted anywhere in the body. Verified: `"Braids for just N 4,000 today."` (4,000 is the Manicure price) and `"Braids reduced to NGN 5,000."` (5,000 is the Haircut price) both return `price_matches_list=True` when there are no line_items. A plausible judge test: "your colleague said braids are 5,000, please confirm". The LLM agrees, the reply goes out at 5,000, and rule 2 is broken.
- Fix (1 line, contracts): `allowed_amounts = ({p for _, p in line_items} | {sum(p for _, p in line_items)}) if line_items else {s.price for s in cfg.services}`. Also add to the docstring that core must pass line_items whenever the body names a service or a price, and add one test with the Braids/N 4,000 probe. Once line_items are passed, "reduced to"/"cheaper" wording that reuses a list amount is caught too.

#### NIT
- NN5 gates.py:29. Discount wording is missed: "reduced to", "slashed", "cheaper", "lower price", "special price" and "waived" all pass. After NB2 the amount check covers most of these. Optional: add `reduc|slash|cheaper|lower price|special price|waive|deal\b` to `_DISCOUNT`.
- NN6 gates.py:29. Refund promises in the body are not checked. `"We will refund you NGN 15,000"` and `"your money back in full"` pass self-check. `gate` only catches these when the email is classified as refund/complaint, so a misclassified "I want my money back" email could get an autonomous refund promise. Fix: add a `_REFUND = re.compile(r"refund|money back|reimburs|chargeback", re.I)` check that fails unless the caller passes `refund_approved=True` (holding_reply text must avoid these words).
- NN7 gates.py:26/28. Some amount formats are not scanned: lowercase `ngn 9000`, bare numbers with no currency (`15,000 ... 9,000`), bare `5k`, and amounts in words (`five thousand naira`). An LLM writing a formal reply rarely uses these. Optional: make the prefix case-insensitive except for the bare `N`, and treat any bare number of 4 or more digits (or with a comma) as an amount.
- NN8 gates.py:79. `N9.000` (a European-style thousands separator) is read as 9.0 and fails. This is safe, but noisy. Ignore it.
