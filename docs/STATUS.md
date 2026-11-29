# Build status

Deadline: Mon 30 Nov, 7:00 pm WAT

| Milestone | State |
| --- | --- |
| M0 Contracts | done |
| M1 Vertical slice (booking email end to end) | done |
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
- Config load path (N10): latest `ConfigVersion.after`, else `config/business.example.yaml`.
  Config is DB-only at runtime; the agent never writes the YAML. Only an owner-approved draft
  creates a new `ConfigVersion`.
- M1 Google integrations run on in-memory placeholders behind the `contracts/tools.py` Protocols;
  real Gmail/Calendar OAuth is wired after M1.
- M1 booking confirmation uses a fixed polite template (no LLM tone call); prices are rendered
  from `find_service` in code.

## Open decisions (owner answers these)
- Product name: deferred (placeholder "Back-Office Agent" in one config field)
- Track (Open / Inbox & Calendar): deferred to M6

## Done
- M1 Vertical slice. 62/62 tests pass.
  - Core: safety, prompts, OpenAI client, classify/extract, decide, self-check, scheduling, act,
    pipeline (inspect -> classify/extract -> decide -> self-check -> act/ask).
  - Integrations (placeholder): in-memory Gmail/Calendar, Sheets stub, pause guard choke point.
  - Runtime: SQLite Store (audit redaction, approvals, pause, rate counter, owner queue),
    system/demo clock, local owner channel, FastAPI poll loop + `/health`, `/demo/*`, `/monitor`,
    `/pause`, `/resume`.
  - Tests: contracts 32, M1 booking 22, runtime 8. Fakes in tests/fakes.py.
  - Review: docs/reviews/m1-vertical-slice.md round 2. B1-B4 fixed; runtime concurrency R1 fixed.
- M1 prereqs: `requirements.txt` created; deps installed; contract suite re-run 32/32 pass.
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
- M1: plan done (docs/plans/m1-vertical-slice.md, 20 criteria, no contract changes). integrations-builder DONE (tools/, channels/; smoke check passed; pause rollback limited to own events). runtime-builder DONE (store/, scheduler/poll, app.py, traces/writer; smoke check passed; poll not run yet, needs core). core-builder DONE (core/ 10 files; smoke: clean booking, unknown item, send-fail rollback pass). Small fixes done (core drops rollback kwarg; poll_once retries paused items). Tests: 100/100 pass; official Trap 01-04 PASS (tests/traps/RESULTS.md). Owner-approved fixes done: gate keeps spam+injection ignored (criterion 21); invalid extraction → ask owner, send nothing (criterion 13). Side effect: core also sends bookings with missing service/time to owner (not only invalid output). M1 review round 1: 2 BLOCKING, 10 NIT (docs/reviews/m1-vertical-slice.md). B1 (pause + failed rollback → duplicate event) and decide.py:81 scope FIXED by core-builder; tests 105/105, Trap 01-04 PASS. Review round 2: B1 + decide FIXED, no new BLOCKING. M1 code DONE. Live demo FAILED: every email (incl. test booking) → backoffice/needs-owner, no action. Cause: OPENAI_MODEL in .env is not a real model (404) → every classify = unclear → owner. Owner fixes .env. API errors now visible in audit + owner alert (tested; 106/106 pass). LIVE DEMO PASSED 29 Nov 14:59: booking classified 0.99 → self-check pass → Calendar event (45 min Haircut) → reply to sender → labelled, marked read, booking row (traces/m1-20261129-145944.jsonl). M1 DONE. Check after re-run: own-address email body read as ~12 chars. Milestone also waits on owner: (1) move credentials.json → secrets/ + .gitignore (B2), (2) live demo run per plan "live demo setup". B2: credentials.json (Google OAuth secret) in repo root, not ignored → OWNER action. NIT to carry into M2: auth on /pause, /resume, /audit before ngrok. Deferred to M6 trap work: case 01 hidden text not alerted, Reply-To domain not checked (02), .ics not shown to LLM (03). Next: reviewer.
- Deps for requirements.txt: fastapi, uvicorn, apscheduler, pydantic, pyyaml, python-dotenv, openai, google-api-python-client, google-auth-oauthlib, pytest, tzdata (Windows needs it for Africa/Lagos).
- Owner decided: architect owns .gitignore (BLOCKED by path guard; owner must add .gitignore to architect in .claude/hooks/guard_paths.py, or create it); runtime-builder owns requirements.txt (DONE; apscheduler not installed yet → `python -m pip install -r requirements.txt`).

## Blocked

## Hours left
~31 (as of Sun 29 Nov, approx. noon WAT; estimate, owner to correct)
