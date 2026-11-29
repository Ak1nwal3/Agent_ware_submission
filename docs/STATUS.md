# Build status

Deadline: Mon 30 Nov, 7:00 pm WAT

| Milestone | State |
| --- | --- |
| M0 Contracts | done |
| M1 Vertical slice (booking email end to end) | not started |
| M2 Owner loop (Twilio webhook, approvals, pause, holding replies, 24h queue) | not started |
| M3 Setup by voice note / photo | not started |
| M4 Proactive (scheduler, chasing, summaries, demo mode) | not started |
| M5 Records (quotes, invoices, reschedule, questions, spam) | not started |
| M6 Ship (monitor, official + own Trap Pack, traces, docs) | not started |

## Decided
- WhatsApp: Twilio sandbox
- LLM: OpenAI API
- Official Trap Pack: received → tests/traps/official/
- Demo business type: hair/beauty salon
- M0 contracts approved by owner
- src/backoffice/__init__.py: none; namespace package

## Open decisions (owner answers these)
- Product name: deferred (placeholder "Back-Office Agent" in one config field)
- Track (Open / Inbox & Calendar): deferred to M6

## Done
- M0 Contracts. tests/test_contracts.py 32/32 pass.
  - Trap Pack analysis: tests/traps/OFFICIAL_FORMAT.md (20 cases, canary-token based, no runner)
  - Plan: docs/plans/m0-contracts.md (criteria 1-17, M1 file split per builder)
  - Contracts: src/backoffice/contracts/ (llm_steps, config, db, tools, pipeline, gates)
  - Config: config/business.example.yaml (Glow Studio Lagos, 8 services)
  - Review: docs/reviews/m0-contracts.md. 3 rounds: B1-B7, NB1, NN1 fixed and verified. NB2 fixed and tested, not re-reviewed (owner decision).

## Carried into M1
- Core writes the price text in emails from find_service/line items. The LLM never writes prices. The body scan stays as a backstop.
- Review NITs deferred: NN2-NN4, NN5-NN8 (discount wording, refund promises, "5k"/words/lowercase amounts).
- Implement + test: label allow-list rejection (B5), audit-row secret redaction (B6), pause check in every tool, invalid LLM JSON → unclear.
- find_service does not normalise inner spaces ("Hair  Coloring" → unknown, fails closed).
- Write a runner for the official Trap Pack (none ships with it).

## In progress

## Blocked

## Hours left
~31 (as of Sun 29 Nov, approx. noon WAT; estimate, owner to correct)
