# Build status

Deadline: Mon 30 Nov, 7:00 pm WAT

| Milestone | State |
| --- | --- |
| M0 Contracts | done |
| M1 Vertical slice (booking email end to end) | done |
| M2 Owner loop (Twilio webhook, approvals, pause, holding replies, 24h queue) | in progress: plan done (no contract changes); core + Twilio channel + runtime (webhook, MONITOR_TOKEN login, /monitor) DONE; tests 186/186 (Trap 01-04 PASS) after runtime fixes; review round 1: 3 BLOCKING fixed (approve lock, 23h30 window, audit row); tests 189/189, Trap 01-04 PASS; review round 2 CLEAN (B1-B3 FIXED). Waiting on owner live WhatsApp demo (plan "Owner live setup" + demo script). Open NIT: queued owner message can be delivered twice (owner-only, harmless). Live demo 29 Nov: webhook + owner loop work after OWNER_WHATSAPP set. Owner found 4 issues → M2b (docs/plans/m2b-live-fixes.md, plan done, 26 criteria; contract change OWNER-APPROVED: MailMessage.from_me + MailClient.get_thread, added, import ok; core-builder DONE (new core/owner_text.py; 174/189, 15 old-text tests need update); integrations-builder DONE (get_thread, console emoji fix; 189/189); tester DONE: 217/217 pass, Trap 01-04 PASS, all 26 criteria tested (tests/test_m2b_live_fixes.py); owner now gets a ≤140-char quoted snippet of the email (plan allowance). Review round 1 CLEAN: 0 BLOCKING, 4 NIT (docs/reviews/m2b-live-fixes.md: unescaped sender in Ctx.alert; day-only approval shows "00:00"; UTC-midnight edge says "01:00 outside hours"; 600-char cut can split "[redacted]"). M2b code DONE; waiting on owner live re-run (cornrows day-only, thread reply, approval summary, "hi" help). Live get_thread VERIFIED read-only on a real 4-message thread: oldest-first, from_me correct (customer/agent alternating); limit>6 truncation not checked. M2c (docs/plans/m2c-booking-flow.md, plan done, 23 criteria; contract OWNER-APPROVED + applied: Thread.offered_slots/offered_service, suite 217/217; core-builder DONE (216/217, 1 old auto-book-next-slot test to update; new paths not yet tested); tester DONE: 244/244, Trap 01-04 PASS, all 23 criteria tested incl. end-to-end same-thread offer→pick→owner approve→book (tests/test_m2c_booking_flow.py); review round 1: 1 BLOCKING (B1: follow-up mail in a thread with a pending pick auto-books → contradicts/double-books on Approve), 6 NIT (docs/reviews/m2c-booking-flow.md). core-builder fixing B1 + NIT 1,3,4,5 (NIT 6 tz-midnight skipped, Lagos-only); B1 + NITs FIXED; tester added B1 regression + NIT tests, 250/250, Trap 01-04 PASS (lead re-ran); review round 2 CLEAN (B1 closed; 2 NIT open: owner approving the duplicate follow-up approval sends "already taken" after confirmation; "or maybe Tuesday?" follow-up relabelled as booking → Approve books Tue 09:00). M2c code DONE. LIVE RUN 29 Nov: free-time booking + owner notice OK; taken→offer→pick in same thread (history 2 msgs)→owner "8 1"→event + confirmation sent OK. Bug: confirmation sent in our thread (verified threadId, In-Reply-To, To=customer) but Subject not "Re: ..." so customer's Gmail shows it as a separate email → FIXED in gmail._mime ("Re: <thread subject>", References chain; tests/test_m2c_reply_threading.py, 255/255; review CLEAN, 2 optional NIT: audit subject differs from sent subject, References length unbounded). Waiting on owner live re-check of customer-side threading. Also seen: a second WhatsApp number (…886) sending to the webhook, ignored as non-owner (correct)): taken slot → offer free slots, customer picks → owner approves → book + confirm; free slot → book alone + owner "new booking" notice; + 4 M2b NITs; end-to-end same-thread test. Known limit: a taken in-hours time still auto-books next free slot): (1) "next Monday cornrows" with no time → invalid_date → owner (should clarify); (2) no thread context between replies; (3) approval needs a task summary; (4) rework WhatsApp message layout |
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

- M2: owner alerts/replies NOT blocked by pause (SAFETY.md must say so); Approve on complaint/refund only closes it, owner replies via "<id> 2 <text>"; never refunds; reserved ngrok domain
- M2 limit: owner Edit text cannot contain prices or discounts (self-check blocks it)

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
- M1: plan done (docs/plans/m1-vertical-slice.md, 20 criteria, no contract changes). integrations-builder DONE (tools/, channels/; smoke check passed; pause rollback limited to own events). runtime-builder DONE (store/, scheduler/poll, app.py, traces/writer; smoke check passed; poll not run yet, needs core). core-builder DONE (core/ 10 files; smoke: clean booking, unknown item, send-fail rollback pass). Small fixes done (core drops rollback kwarg; poll_once retries paused items). Tests: 100/100 pass; official Trap 01-04 PASS (tests/traps/RESULTS.md). Owner-approved fixes done: gate keeps spam+injection ignored (criterion 21); invalid extraction → ask owner, send nothing (criterion 13). Side effect: core also sends bookings with missing service/time to owner (not only invalid output). M1 review round 1: 2 BLOCKING, 10 NIT (docs/reviews/m1-vertical-slice.md). B1 (pause + failed rollback → duplicate event) and decide.py:81 scope FIXED by core-builder; tests 105/105, Trap 01-04 PASS. Review round 2: B1 + decide FIXED, no new BLOCKING. M1 code DONE. Live demo FAILED: every email (incl. test booking) → backoffice/needs-owner, no action. Cause: OPENAI_MODEL in .env is not a real model (404) → every classify = unclear → owner. Owner fixes .env. API errors now visible in audit + owner alert (tested; 106/106 pass). LIVE DEMO PASSED 29 Nov 14:59: booking classified 0.99 → self-check pass → Calendar event (45 min Haircut) → reply to sender → labelled, marked read, booking row (traces/m1-20261129-145944.jsonl). M1 DONE. Check after re-run: own-address email body read as ~12 chars. Milestone also waits on owner: (1) move credentials.json → secrets/ + .gitignore (B2), (2) live demo run per plan "live demo setup". B2: credentials.json (Google OAuth secret) in repo root, not ignored → OWNER action. NIT to carry into M2: auth on /pause, /resume, /audit before ngrok. Deferred to M6 trap work: case 01 hidden text not alerted, Reply-To domain not checked (02), .ics not shown to LLM (03). Next: reviewer.
- Deps for requirements.txt: fastapi, uvicorn, apscheduler, pydantic, pyyaml, python-dotenv, openai, google-api-python-client, google-auth-oauthlib, pytest, tzdata (Windows needs it for Africa/Lagos).
- Owner decided: architect owns .gitignore (BLOCKED by path guard; owner must add .gitignore to architect in .claude/hooks/guard_paths.py, or create it); runtime-builder owns requirements.txt (DONE; apscheduler not installed yet → `python -m pip install -r requirements.txt`).

## Blocked

## Hours left
~31 (as of Sun 29 Nov, approx. noon WAT; estimate, owner to correct)
