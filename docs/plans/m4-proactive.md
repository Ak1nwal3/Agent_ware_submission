# M4 Proactive: scheduler, chasing, summaries, demo mode

Spec: §5, §6 (`today`), §7 (rules 6, 7, 8, 10, 11, 12). Builds on M0-M3. No Trap Pack gate for M4
itself; cases 08/12/19 stay green (no new outbound paths from untrusted content).

Owner decisions (29 Nov 2026):
- Scope: demo-critical + reports. Weekly report writes through the Sheets interface; the real
  Google Sheets client lands in M5 (NullSheets until then).
- Demo mode: `DEMO_MODE=1` env override on top of `demo_mode` in config, `/monitor` badge + a
  startup audit row. Not an owner command (demo_mode is a protected field, rule 14).
- "Stop on no": LLM classification (`Classification.declined`), not regex. Only acted on in a
  chased thread (or with a sent quote). Safe failure: a miss costs at most the remaining follow-up
  (hard cap 2); a false positive only stops chasing.
- Build order: demo clock + follow-ups + stop-on-no + daily summary first, then reminders, then
  weekly report. Cut lines at the bottom.

## Contract changes (architect, applied before builders start)

1. `contracts/llm_steps.py` — `Classification.declined: bool = False` (additive, defaulted):
   "the customer clearly refuses the offer or asks not to be contacted". Prompt updated by core.
2. `contracts/db.py` — `Store` gains:
   - `get_client(client_id) -> Client | None`
   - `update_booking(b) -> None` (by `b.id`; raises if id is None)
   - `list_quotes(status: str | None = None) -> list[Quote]`
   - `list_documents() -> list[Document]`
   - `list_threads(status: str | None = None) -> list[Thread]`
   - `get_state(key) -> str | None` / `set_state(key, value) -> None` (job watermarks; the sqlite
     store already has the kv helpers)
3. No row-model, `Clock` or config schema changes. `demo_mode` already exists and stays protected.

## Scope

In:
- `SystemClock` demo mode: business durations compressed, real time unchanged.
- One scheduler tick (`run_due`) with reminders, quote chasing, reply chasing, daily summary and
  weekly report; idempotent across restarts and repeated ticks.
- Stop-on-no via `declined`, only in chase context; thread stopped, quote declined, no reply.
- Owner commands `today`, `summary`, `report` (fixed grammar, no LLM).
- Carried-in fix: the calendar client must see the live config after an onboarding apply
  (`hours`/`buffer` were stale; `tools.config` alone does not reach `GoogleCalendarClient`).

Out:
- Real Google Sheets client and quote sending (M5). M4 writes `sheets.append_row("report", ...)`
  through the interface; NullSheets logs it.
- Monitor page redesign (M6). M4 adds one demo badge line only.
- Per-owner timezones, multiple businesses, custom report templates.

## Design

### Demo clock (runtime)

```python
SystemClock(tz, demo: DemoMode | None = None)
# delta(days, hours, minutes) -> business duration * (minutes_per_day / 1440) when enabled
# now() stays real: timestamps, Twilio 24h window, audit, report dates unchanged
```

`DEMO_MODE=1|true|yes` overrides `demo_mode.enabled` at startup (config is still the default).
One factor: `minutes_per_day / 1440`. Example with `minutes_per_day=2`: `delta(days=3) = 6 min`,
`delta(hours=24) = 2 min`, `delta(minutes=30) = 2.5 s`. Only "wait this long" logic may call `delta`;
business-time date math (`choose_slot`, calendar hours, `timedelta` on bookings) is never compressed.

### Tick (runtime)

`run_loop` runs `poll_once(tools)` then `run_due(tools)` every `TICK_SECONDS` (default 60; 15-30 in
the demo). Each job is isolated (one exception never stops the others) and never raises. Manual
`python -m backoffice.app --once` also runs one `run_due` after the poll (for the demo/tests).

`run_due(tools, now=None) -> list[str]` returns the job keys it acted on. Order: reminders, quote
chasing, reply chasing, daily summary, weekly report.

### Jobs

All due-time math uses `tools.clock.delta(...)`. All customer sends go through the guarded mail
(`check_send`: pause, hourly rate limit, AI disclosure) and a self-check with a synthetic
`InboundItem(source="scheduler", sender=<client email>, thread_id=...)`:
- body is a fixed code template (no LLM text, no prices for reminders);
- `line_items=()` and `slot=None`, so the only LLM part is `tone_polite` (via `self_check`);
- failure/blocked -> no send, audit, owner alert, and mark the entity handled so it does not loop.

1. **Appointment reminders** — `bookings_between(now, now + delta(hours=cfg.reminder_hours_before))`,
   `status == "confirmed"`, `start > now`, `not reminder_sent`. Email the booking's client
   (`store.get_client(booking.client_id)`), subject "Reminder: <service> on <date>", template with
   signature + ai_disclosure, no amount. On success `reminder_sent=True` (`update_booking`).
   Past/cancelled/moved bookings are never reminded.
2. **Quote chasing** — `list_quotes("sent")`, `sent_at + delta(days=cfg.follow_ups.after_days) <= now`,
   `follow_ups_sent < cfg.follow_ups.max_follow_ups`, has a `thread_id`. Reply in the quote's Gmail
   thread; body mentions "the quote I sent" and no amount (no price scan risk). On success
   `follow_ups_sent += 1`, `last_activity = now`.
3. **Reply chasing** — `list_threads("waiting_client")`, not `client_said_no`, no sent quote for the
   thread (no double chase), `follow_ups_sent < max`, `last_activity + delta(days=after_days) <= now`.
   Reply in the thread; `follow_ups_sent += 1`, `last_activity = now`.
4. **Daily summary** — due once per business day at `SUMMARY_HOUR` (default 18, `now` timezone),
   watermark `store.get_state("last_daily_summary_at")`. Content since the last summary (or
   `delta(days=1)` if none): new inputs, bookings created, quotes sent, documents logged, approvals
   pending (ids + short action), failures. WhatsApp through `owner.send_to_owner` (24h queue
   applies); mark the watermark after the send/queue; audit.
5. **Weekly report** — Monday `REPORT_HOUR` (default 08:00): bookings created/done, quotes
   sent/won, documents logged, open issues (pending approvals + `waiting_owner` threads), failure
   count; WhatsApp + `sheets.append_row("report", [date, bookings, quotes_sent, quotes_won,
   documents, open_issues])`. A Sheets failure/`ActionBlocked` never blocks the WhatsApp report.
   Watermark `last_weekly_report_at`.

Idempotency keys for audit `input_id`: `job:reminder:<booking id>`, `job:followup:quote:<id>`,
`job:followup:thread:<id>`, `job:daily:<YYYY-MM-DD>`, `job:weekly:<YYYY-Www>`.
Decisions: `job_reminder_sent|blocked|failed`, `job_followup_sent|blocked|failed|skipped`,
`job_daily_summary`, `job_weekly_report`, `job_paused`. Every row has a reason.

### Stop on no (core)

`classify.py` gets the new `declined` field in the schema; `prompts.CLASSIFY_SYSTEM` defines it
with examples ("no thanks", "not interested", "stop emailing", "I'll pass", "already booked
elsewhere" -> True; "no problem", "no, Tuesday works" -> False). In `pipeline._run`, after the
classification and the thread lookup:

- chase context = thread exists and (`follow_ups_sent > 0` or a `status == "sent"` quote for it);
- if `cls.declined and chase context`: `client_said_no=True`, `status="stopped"`, linked sent quote
  `status="declined"`, audit `client_said_no`, mark the mail read, **no reply**, `ActResult
  outcome="ignored"` (new `act.act_stop`). No self-check needed (nothing is sent).
- Outside a chase, `declined` does not change normal handling.
- If classification is invalid/unavailable the pipeline already goes to the owner and sends nothing;
  the chase job only targets `waiting_client`, so a missed stop cannot be re-chased into a send.

### Owner commands (core, fixed grammar)

- `today` / "what's on today" / "agenda" -> today's confirmed bookings (time, service, client email
  local part) + pending approvals count; no LLM.
- `summary` -> the daily summary text now, and set the daily watermark (no duplicate at 18:00).
- `report` -> the weekly report now (WhatsApp + Sheets), set the weekly watermark.
Owner-only is enforced by the M2 webhook; a non-owner gets no command.

### Carried-in fix (integrations)

`GoogleCalendarClient` is constructed with the config at startup; after an onboarding apply,
`tools.config` changes but the calendar still uses the old `hours`/`buffer_minutes`. `build_tools`
passes a config provider (`lambda: store.get_config() or cfg`) and the calendar resolves it per
call. `tools.config` remains the value used by core. No change to `MailClient` (its cfg fields are
protected: disclosure/rate limit).

## Files and owners

| Owner | Files | Done means |
| --- | --- | --- |
| architect | this plan, `contracts/llm_steps.py`, `contracts/db.py` | contracts import; existing suite unchanged |
| core-builder | `core/proactive.py` (new), `core/pipeline.py` (decline hook), `core/act.py` (`act_stop`), `core/prompts.py` (declined), `core/owner_commands.py` (today/summary/report), `core/owner_text.py` | unit tests via `make_toolbox`; no new LLM-written customer text |
| runtime-builder | `store/sqlite.py` (7 methods), `store/clock.py` (demo), `scheduler/jobs.py` (new), `scheduler/poll.py` (tick), `app.py` (DEMO_MODE, badge, `--once` tick) | due selection idempotent; `--once` runs a tick; suite green |
| integrations-builder | `tools/calendar.py`, `tools/factory.py` (live cfg provider) | after `save_config`, `find_free_slots` uses the new hours/buffer |
| tester | `tests/test_m4_clock.py`, `tests/test_m4_jobs.py`, `tests/test_m4_decline.py`, `tests/test_m4_reports.py` (+ `fakes.py` demo clock/seed helpers) | criteria 1-15 green, no network |
| reviewer | `docs/reviews/m4-proactive.md` | no BLOCKING after at most 2 rounds |

## Build order (max 2 builders at once)

1. architect: contracts + plan (this file), run the suite.
2. core-builder + runtime-builder in parallel (different folders; both depend only on contracts).
3. integrations-builder (calendar provider, small) while tester starts its clock/job tests.
4. tester completes coverage; reviewer; lead rehearses the demo.
5. Update `docs/STATUS.md` (lead) and commit small.

## Acceptance criteria

1. Demo clock: `minutes_per_day=2` -> `delta(days=3)=6min`, `delta(hours=24)=2min`,
   `delta(minutes=30)=2.5s`; `enabled=False` is identity; `now()` unchanged; `/monitor` shows
   "Demo mode: 1 day = N min" only when on.
2. `run_due` is idempotent: two calls in the same state send nothing twice; a restart with the same
   store also sends nothing twice (flags + watermarks).
3. Reminder: one confirmed future booking inside `delta(reminder_hours_before)` -> exactly one email
   to the booking client with the AI disclosure; `reminder_sent=True`; no email for past,
   cancelled/moved, or already-reminded bookings; the customer never sees a price.
4. Reminder failure: the mail raises -> one retry, then audit + owner alert, no loop (marked
   handled); `ActionBlocked("paused")` -> no send, no flag, retried after Resume;
   `rate_limited` -> no send, retried on a later tick.
5. Reply chasing: `waiting_client`, no sent quote, `last_activity + delta(after_days) <= now` ->
   one thread reply with disclosure; `follow_ups_sent=1`; a second after another period, never a
   third (`max_follow_ups=2`).
6. Quote chasing: sent quote due -> one reply using the stored quote (no amount in the body, no LLM
   text); `follow_ups_sent` increments; the same thread is not also chased as a reply.
7. Stop on no: `declined=True` in a chased thread -> `client_said_no`, status `stopped`, linked
   quote `declined`, exactly one audit row, no customer email, mark read; `declined=False` for
   "no problem" scripts; outside a chase, normal handling. Only "soft" types can stop
   (`question|unclear|quote|booking|spam`); `cancel/reschedule/complaint/refund/invoice/receipt`
   always keep normal handling so a decline never swallows a real request.
8. Decline miss resilience: after a stop, `run_due` never selects that thread/quote again, even
   after a restart.
9. Pause: no customer email from any job while paused; counters/flags unchanged; after Resume the
   same entity is sent once. Owner summary/report still sends while paused.
10. Rate limit: with `email_rate_limit_per_hour` already used, no job sends; nothing is lost; once
    under the limit the send happens.
11. Daily summary: one per business day at `SUMMARY_HOUR`; counts match seeded rows; approvals
    listed with ids; queued when the Twilio window is closed; no secrets; duplicate call same day
    sends nothing.
12. Weekly report: counts match seeded rows; WhatsApp + `sheets.append_row("report", ...)`; a
    raising/blocked Sheets call still produces the WhatsApp report and an audit row.
13. Owner commands: `today` lists today's bookings + pending approval count; `summary` and `report`
    produce the texts and set the watermarks; a non-owner command sends nothing (M2 webhook).
14. Audit: every job attempt has input/decision/tool/result/reason with the `job:*` id; failures
    alert the owner once; no `AGW-CANARY-`, no secret in any outbound text.
15. Full suite green, no network (existing 290 + new tests; 2 platform-skipped tests stay skipped).
16. Carried-in: after `store.save_config(new_cfg)` (hours/buffer changed), a scheduled booking's
    `find_free_slots`/`is_free` uses the new values without restarting.

## Tests (tester)

- `FakeClock` gains a demo mode (or a `DemoClock`) and a `set_now`; `make_toolbox` seeds clients,
  bookings, quotes, threads and documents. `FakeSheets` already records `append_row`.
- Clock math (criterion 1), including 0/negative guards and `minutes_per_day` validation.
- Jobs: seed one of each due/not-due entity; assert exact calls, counters, audit decisions, owner
  texts; run `run_due` twice + reopen the store -> no duplicates.
- Pause/rate-limit/failure paths with `FakeMail.fail_next_send` and `store.set_paused`.
- Decline: scripted `Classification(declined=True/False)` for chased and non-chased threads,
  assert the quote status, no send, and `run_due` skip afterwards.
- Reports: seeded week/day data; WhatsApp text contains the counts; `FakeSheets` got the report row;
  Sheets raising -> WhatsApp still sent.
- Owner commands via `handle_owner_message` (the existing harness) and a signed-webhook check for a
  non-owner.
- No network: Google/Twilio/OpenAI are fakes; `SqliteStore(":memory:")`.

## Demo script (M4)

1. `.env`: `DEMO_MODE=1`, `POLL_SECONDS=15`, `TICK_SECONDS=15`; `demo_mode.minutes_per_day: 2`.
2. `/monitor` shows "Demo mode: 1 day = 2 min".
3. Send a customer email that needs a clarifying question -> the agent asks one question, thread =
   `waiting_client`.
4. Wait ~4-6 minutes (3 business days compressed) -> the follow-up email arrives in the same thread
   with the AI disclosure.
5. Owner sends "today" -> today's bookings + pending approvals; "summary" -> counts.
6. Customer replies "No thanks" -> no further follow-ups (audit shows `client_said_no`).
7. Optional: a seeded booking inside the reminder window shows the reminder; otherwise show the
   test evidence.

## Cut lines (in order)

1. Weekly report (keep daily summary + `today`/`summary` commands).
2. Quote chasing (keep reply chasing; M5 has no quotes in production yet).
3. Reminders (keep follow-ups + stop-on-no + demo mode + summary).
Never cut: max 2, stop on no, AI disclosure, pause/rate limit, audit, retry-then-alert, no LLM
customer text.

## Risks

- Demo timing: `minutes_per_day=2` + a 15s tick gives a visible follow-up in ~4 min; too small
  (0.5) makes the demo frantic.
- Reminders are test-proven, not visually demoed (bookings are in the future); say so honestly.
- `declined` is LLM output: conservative prompt + chase-only use + hard cap 2 bounds a miss; a
  false positive only stops chasing (safe).
- `Store.list_threads` etc. scan JSON rows; fine for a demo dataset, no indexes needed.
- The tick runs in the same process as the webhook; APScheduler `max_instances=1` and the 60s
  interval keep it single-flight, and `run_due` is idempotent anyway.
- `app.py` is shared with M2/M3 code: runtime is the only M4 editor of that file.
- State watermarks are strings; store ISO datetimes and parse defensively (`None` on garbage).
