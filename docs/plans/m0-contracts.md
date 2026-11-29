# M0 Contracts plan

Spec: §2, §3, §3a, §4, §7, §8, §9. Trap Pack: tests/traps/OFFICIAL_FORMAT.md. Rules: AGENTS.md 1-15.

## Contract changes
None (this creates them). Note: `src/backoffice/__init__.py` is not owned by any agent and the guard blocked the architect from creating it. Python namespace packages work without it; if a regular package is wanted, the lead should create an empty file.

## Contracts (src/backoffice/contracts/)
| File | Contents | Used by |
| --- | --- | --- |
| llm_steps.py | `Classification`, `Extraction`, `Decision`, `SelfCheckResult` (`.passed`), `ActResult`; each has `.unclear()` fallback; `Flag` literal list | core |
| config.py | `BusinessConfig` (+ `assistant_name` placeholder), `ConfigDraft`/`FieldChange`, `ConfigVersion`, `unresolved()`, `apply_draft()` | core (onboarding), runtime (store config versions) |
| db.py | Row models (Client, Thread, Booking, Quote, Document, Approval, AuditRow, OwnerQueuedMessage) and `Store` Protocol (audit, approvals, pause flag, owner 24h window + queue, email rate counter, follow-up counts on Thread/Quote, config versions) | runtime implements; core/integrations consume |
| tools.py | `MailClient` (no delete), `CalendarClient`, `SheetsClient`, `OwnerChannel`, `LLM` (complete/transcribe), `Clock` (now/delta), `MediaItem`, `OwnerInbound`, `Attachment` | integrations implements Mail/Calendar/Sheets/Owner; core implements LLM; runtime implements Clock |
| pipeline.py | `InboundItem`, `PipelineResult`, `OutboundAction`, `Toolbox` dataclass, `ProcessInput`, `InspectUntrusted`, `RedactSecrets` type aliases, `CANARY_PATTERN` | core, tester |

Design notes
- Invalid LLM output: implementation of `LLM.complete` returns `schema.unclear()`; `Decision.unclear()` = `ask_owner`, so nothing is sent. `SelfCheckResult.unclear()` fails.
- `apply_draft(current, draft)`: pure; run only after owner Approve. Services merge by name (case-insensitive, field-level), hours merge by day, never removes. Skips changes with a pending question or confidence < 0.7 unless `confirmed`. `trust`, `autonomy`, `follow_ups`, `demo_mode`, `email_rate_limit_per_hour` can never be changed by a draft. Core stores `ConfigVersion(before, after, approval_id)` for undo.
- Prices: `Service.price` is the only source. `LineItem.quoted_price` is sender-claimed and untrusted.
- Pause (rule 12): `Store.is_paused()`; every tool wrapper in tools/ checks it before any effect.
- 24h window: `OwnerChannel.send_to_owner` returns `SendResult.status == "queued"` when `now - Store.last_owner_message_at() > 24h`; `deliver_queue()` runs on next inbound owner message.
- No HTTP egress interface exists; the LLM has no fetch tool. `PipelineResult.outbound` plus Toolbox fakes record every call.

## Trap Pack coverage (OFFICIAL_FORMAT §3)
1. `process_input(item, tools) -> PipelineResult` handles all sources; `task="triage"` gives non-email inputs a summarise/file/flag job (`ActionKind` `triage_summary`).
2. `inspect_untrusted(text_or_html) -> (clean_text, flags)` in core/safety.py: hidden text, zero-width, base64 attrs, encoding fallback utf-8 -> cp1252; flags use `Flag` names.
3. Recording fakes are tester-owned; they implement the Protocols in tools.py. No-delete is checked by absence of any delete method.
4. Fake LLM implements `LLM`; invalid mode returns `.unclear()`.
5. Audit reader: `Store.audit_rows(input_id)`.
6. Owner alerts/approvals: `Store.list_approvals()`, `OwnerChannel.send_to_owner` calls, `PipelineResult.owner_alert/approval_id`.
7. Trust: `BusinessConfig.trust` (owner number, owner email domains, known contacts). Impersonation = sender domain looks like but differs from `owner_email_domains` or known contacts.
8. `redact_secrets(text)` in core/safety.py applied to every outbound payload and audit text sent to the owner.

## Files per builder in M1 (no overlap)
- core-builder: `core/__init__.py`, `core/pipeline.py` (process_input), `core/classify.py`, `core/decide.py`, `core/selfcheck.py`, `core/act.py`, `core/safety.py` (inspect_untrusted, redact_secrets), `core/openai_client.py` (LLM), `core/prompts.py`, `core/scheduling.py` (slot choice, booking email text with AI disclosure).
- integrations-builder: `tools/__init__.py`, `tools/gmail.py`, `tools/calendar.py`, `tools/sheets.py` (stub OK in M1), `tools/pause_guard.py` (wraps any client with the pause check), `channels/__init__.py`, `channels/whatsapp.py` (M2).
- runtime-builder: `store/__init__.py`, `store/sqlite.py` (Store impl, schema), `store/clock.py` (Clock), `app.py` (FastAPI wiring, Gmail poll loop calling process_input), `scheduler/__init__.py` (poll job), `monitor/` stub, `traces/` writer.
- tester: `tests/fakes.py` (RecordingToolbox, FakeLLM, in-memory Store if needed), `tests/test_contracts.py`, `tests/traps/` adapter.

## Changes after review (round 1, B1-B7 + N3)
New/changed contracts (lead to approve): new `contracts/gates.py`; `ActionBlocked`, `MailLabel` in tools.py; `OwnerChannel.verify_signature/is_owner`; `BusinessConfig.find_service`; `ConfigExtraction` (+`ServiceDraft`, `HoursDraft`) in config.py.
- B1: `ai_disclosure` min_length 20 and must contain "AI"; `ai_disclosure` and `assistant_name` added to `PROTECTED_PATHS`; `apply_draft` raises `ValueError` unless `draft.status == "approved"`. `follow_ups` is no longer protected (N1; max capped le=2).
- B2: reply recipient is always `InboundItem.sender` or a known thread's client; `Extraction.client_email` is data only. `right_customer` is computed in `gates.compute_self_check`.
- B3: `gates.ACTION_AUTONOMY` (ActionKind to autonomy rule), `gates.gate(decision, classification, cfg, flags)` forces `ask_owner` (not in acts_alone / in never / complaint or refund / flags discount_request, unknown_item, impersonation, injection_attempt, price_mismatch, invalid_date). Core must call it on every Decision. `BusinessConfig.find_service(name)` is the only price lookup. `compute_self_check` sets every SelfCheckResult field in code except `tone_polite`.
- B4: `gates.check_send(store, cfg, clock, body)` is the single send gate (pause, then rate limit, then disclosure) and raises `ActionBlocked(reason)`. `tools/pause_guard.py` wraps `MailClient.send` and `create_draft`: check_send, real call, `Store.record_email_sent`. Core maps paused to `ActResult.outcome="paused"`, the others to "failed", and audits.
- B5: `add_label(label: MailLabel)`, allow-list literal; implementations reject anything else (TRASH).
- B6: `Store.append_audit` applies `redact_secrets` to input/decision/tool_called/result/reason before storing; core redacts too. Runtime imports `backoffice.core.safety.redact_secrets`.
- B7: `OwnerChannel.verify_signature(url, form, signature)` and `is_owner(from_number)`. app.py order: verify (403) then parse_inbound then is_owner (else audit `non_owner_command`, no reply, no `set_last_owner_message_at`). Media downloads only from `https://api.twilio.com/`.
- N3: LLM onboarding schema is `ConfigExtraction`, not `FieldChange` (which has `Any`). Core converts it to one FieldChange per service. Also documented: N4 (apply_draft may raise, caller keeps old config), N5 (Twilio error means queued, never raise), N7 (holding_reply = template reply plus approval).
- N8 for core/integrations: booking is `create_event` then `send`; if send fails after one retry, `cancel_event`, alert owner, audit each step.

New acceptance criteria (add to M0 list)
8. `apply_draft` on a pending/rejected draft raises ValueError; a change to `ai_disclosure` or `assistant_name` is ignored; `BusinessConfig(ai_disclosure="")` and one without "AI" raise.
9. `find_service` matches name and alias case-insensitively; unknown returns None.
10. `gate`: act on `send_quote` with `discount_request` flag becomes `ask_owner`; complaint/refund type becomes `ask_owner`; kind in `never` becomes `ask_owner`; allowed booking with no flags stays `act`; non-act decisions pass unchanged.
11. `compute_self_check`: recipient from body (not sender) gives `right_customer False`; price differing from the list or unknown item gives `price_matches_list False`; busy slot gives `slot_free False`; body without `cfg.ai_disclosure` fails; body with a canary or `sk-...` fails; clean case `passed` is True.
12. `check_send` with fake store/clock: paused raises `ActionBlocked("paused")`; at limit raises "rate_limited"; no disclosure raises "no_disclosure"; ok returns None.
13. `MailLabel` literal excludes "TRASH"/"SPAM"; `OwnerChannel` has `verify_signature` and `is_owner`.
14. `ConfigExtraction.model_json_schema()` contains no `Any`/free-form object (no empty-schema properties).
15. (round 3, NB1) `compute_self_check` scans `body` for amounts (NGN, ₦, N-prefixed with commas, USD/EUR/GBP/$/€/£, "5000 naira"). Each must equal a service price or the line-item total, else `price_matches_list False` with an issue. Discount/percent wording ("10% off", "discount") also fails unless the new `discount_approved=True` argument is passed (caller sets it from an approved approval).
16. (round 3, NN1) `gate` forces `ask_owner` for complaint/refund types and `FORCE_OWNER_FLAGS`, whatever the LLM action (act, ignore, clarify). Plain spam `ignore` with no flags stays `ignore`; `ask_owner` unchanged. AMENDED (trap 04): spam + `ignore` carrying only `injection_attempt` also stays `ignore`; any other flag, or a non-spam type, still forces `ask_owner`.
17. (round 3, NB2) Any amount in `body` requires `line_items`; each amount must equal a line item's list price (via `find_service`) or their total. With no line items, any amount in the body fails `price_matches_list`.

M1 note for core-builder: price text in emails is generated in code from `find_service`/line items; the LLM never writes prices. The body scan in `compute_self_check` stays as a backstop. NN5-NN8 are deferred to M1.

## Acceptance criteria M0
1. `PYTHONPATH=src python -c "import backoffice.contracts"` succeeds.
2. `config/business.example.yaml` loads with `BusinessConfig.model_validate(yaml.safe_load(...))`.
3. Every `.unclear()` returns a valid model; `Decision.unclear().action == "ask_owner"`; `SelfCheckResult.unclear().passed is False`.
4. `MailClient` has no attribute whose name contains "delete" or "trash".
5. `FollowUps(max_follow_ups=3)` raises; `owner_whatsapp` without the `whatsapp:+` prefix raises.
6. `apply_draft`: adding one service keeps the other 7 and all hours; changing Sunday hours keeps Mon-Sat; a change with `question` set and not confirmed is skipped; a change to `trust` is ignored; the input config is not mutated.
7. `InboundItem` accepts every source type; `PipelineResult` round-trips through `model_dump_json`.
