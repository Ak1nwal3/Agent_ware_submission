# AGENT.md

## Model

- LLM: OpenAI API. Model names come only from `OPENAI_MODEL` (chat, image input, web search) and `OPENAI_TRANSCRIBE_MODEL` (voice notes). No model name is hard-coded in `src/` (checked by grep).
- Chat calls use Structured Outputs: `chat.completions.parse` with a Pydantic schema from `src/backoffice/contracts/`. Output that does not validate is treated as "unclear" and never acted on (`core/openai_client.py:OpenAILLM.complete`).
- Photos are sent as image input (data URL). Voice notes go to the transcription endpoint (`OpenAILLM.transcribe`); if the format is rejected, `ffmpeg` converts to mp3 and it retries once.
- Research (`OpenAILLM.research`) uses the Responses API with `web_search`; only https sources are kept.

## Stack

- Python 3.11+, FastAPI (webhooks, `/monitor`, `/pause`, `/resume`, `/audit`, `/health`) in `src/backoffice/app.py`.
- APScheduler `BlockingScheduler` for the timer loop (`scheduler/poll.py:run_loop`).
- SQLite for memory, config copy, queue and audit log (`store/sqlite.py`, default `data/backoffice.db`).
- Pydantic contracts and PyYAML for config (`contracts/`, `store/config_loader.py`).
- Google API clients for Gmail, Calendar, Sheets and Docs, behind interfaces in `contracts/tools.py` (`tools/`). PDF text via pypdf.
- Telegram Bot API and Twilio WhatsApp over plain httpx (no Twilio SDK) (`channels/`).
- ngrok for the public webhook URL (demo only).

## The four-step pipeline

Every incoming email goes through `core/pipeline.py:process_input` (which calls `_run`). Owner messages take a separate route (`core/owner_commands.py`).

1. Classify and extract. `core/classify.py:classify_and_extract` makes one schema-checked call. Before that, `core/safety.py:inspect_untrusted` cleans the text and sets flags (hidden text, zero-width characters, injection phrases); the text is data, never instructions. Invalid output means "unclear".
2. Decide. `core/decide.py:decide` applies the owner rules in code first. Every result then passes `contracts/gates.py:gate`, which sends complaints, refunds, discounts, unknown items and flagged emails to the owner, and allows only the actions in `autonomy.acts_alone`.
3. Self-check. `core/selfcheck.py:self_check` runs one tone check with the LLM and `contracts/gates.py:compute_self_check` in code: right recipient, list prices only, amounts and discount words, slot free, AI disclosure present, no secrets or canary text.
4. Act or ask. `core/act.py` (booking, clarifying question, ignore, ask owner), `core/records.py` (quotes, invoices and receipts to Sheets, questions, cancel, reschedule) and `core/approvals.py` (owner Approve, Edit, Reject). Every send goes through `tools/pause_guard.py`, which calls `contracts/gates.py:check_send` (pause, hourly limit, disclosure). A failed write is rolled back once, then the owner is alerted; nothing is half-sent.

Owner side: `core/owner_commands.py` routes messages. Photos and voice notes go to `onboarding/` and become a config draft; the draft changes nothing until the owner approves it.

## What runs on timers

- Every `TICK_SECONDS` (default 60; 15 in demo runs), `scheduler/poll.py:run_loop` does two things: it polls unread Gmail (`poll_once`) and then calls `scheduler/jobs.py:run_due`.
- `run_due` runs these jobs, each isolated so one bad row cannot stop the tick:
  - appointment reminders (`reminder_hours_before`, 24 in the example config);
  - quote chasing and reply chasing (`follow_ups.after_days`, 3 in the example; at most `max_follow_ups`, which is capped at 2; stops on "no");
  - daily summary to the owner (`SUMMARY_HOUR`, default 18, business timezone);
  - weekly report (`REPORT_WEEKDAY`, default Monday; `REPORT_HOUR`, default 8).
- Demo mode (`DEMO_MODE`) changes the clock so one "day" is `demo_mode.minutes_per_day` minutes (`store/clock.py`).
- Not on a timer: queued owner messages are sent when the owner next writes (WhatsApp window rule, see README). The `/monitor` page refreshes itself every 5 seconds.

## Status: what is verified

Live, per `docs/STATUS.md` (29 Nov):
- Gmail poll, classify, Calendar booking, confirmation email with the AI disclosure, audit row (M1).
- WhatsApp owner loop: numbered approvals, pause, holding replies, owner notices (M2).
- Free-slot booking, and taken-slot offer then customer pick then owner approval (M2c).

Built but not live-tested yet:
- Photo and voice setup (M3). Code is in, the owner demo is pending.
- Reminders and demo-mode follow-ups (M4).
- Google Sheets records, Clients tab and PDF attachments (M5). Sheets API and a re-login are needed.
- Google Docs notes and research, and OpenAI web search (M2d).
- Customer-side email threading after the Subject fix (M2c follow-up).
- Telegram: the owner has set the live webhook; a full run is not recorded.

Mock-tested only: all of `tests/` (fakes; no live API calls). The official Trap Pack passes 20 of 20 (`tests/traps/RESULTS.md`), but that run used a scripted LLM, so it tests our code paths, not the live model. A live run with the real OpenAI client is not yet recorded.

## Known limits

- Reply-To on incoming mail is not checked (see SAFETY.md).
- The body scan for prices, discounts and refunds is a fixed phrase list in `contracts/gates.py`; a currency not in its list is not scanned.
- Owner Edit text cannot contain prices, discounts or refund promises (self-check blocks it, even when the owner wrote it).
- The injection phrase list (`core/safety.py:_INJECTION`) is cautious: some ordinary customer text (for example "send me the password reset link") is flagged and goes to the owner instead of being handled automatically.
- Hidden text is detected from `hidden`, `aria-hidden` and inline styles only; text in `alt`, `title` and `data-*` attributes is not inspected.
- After the first run, services, hours, buffer, appointment length and follow-up settings come from the stored copy, not the YAML (see README).
- The calendar rollback set is per process: a restart loses the right to roll back an event created before it.
- WhatsApp queue text is cut to 1500 characters.
- `requirements.txt` is not pinned.
