# Review: M4 branch fit (origin/m4 bb167e8 onto master 787ee7f)

Scope: `git diff master...origin/m4` (base a6bcd7b), plan docs/plans/m4-proactive.md, branch review
docs/reviews/m4-proactive.md, spec §M4, AGENTS.md rules 1, 7, 8, 10, 11, 12.
Trial merge in a throwaway worktree (removed afterwards). Conflicts: docs/STATUS.md,
core/owner_commands.py, tests/fakes.py. With the resolution in section 4, **497 passed, 1 failed**.
The one failure is `test_e2e_m1.py::test_trace_writer`: `traces/` (including `traces/writer.py`) is
gitignored, so it is missing from a fresh checkout. That is a known issue that predates M4.

**Verdict: merge, then fix the items marked "at merge". 0 BLOCKING, 7 NIT.**

## 1. M4 quality and safety on its own

- Single clock: `store/clock.py:20-37`. `now()` stays real time and only `delta()` is compressed
  (factor `minutes_per_day/1440`; a bad or <=0 value means identity). Every job due date goes
  through `tools.clock.delta` (`scheduler/jobs.py:76,121,151,178,215`). OK.
- Rule 7: the cap `follow_ups_sent >= max_follow_ups` is checked twice (`jobs.py:109,148`,
  `core/proactive.py:319,365`). An `after_days` watermark survives a restart (`proactive.py:271-290`).
  An audit-row dedupe covers a swallowed mark (`proactive.py:137-147`). Stop on no is
  `pipeline.py:_stop_on_no`: it only fires inside a chased thread and only for soft types, and it
  sets `client_said_no`/`stopped`, declines the quote and sends nothing. OK.
- Rate limit, AI disclosure and pause: every customer send goes through `GuardedMail.send` →
  `check_send`. Each template adds `cfg.ai_disclosure` (`proactive.py:101,110,119`). A pause check
  runs before the self-check (`proactive.py:129-135`), so Resume sends exactly once. Owner reports
  still go out while paused (master's documented rule). OK.
- Rule 11: `ctx.retry` retries once, then a `job_*_failed` audit row plus an owner alert
  (`proactive.py:193-200`). Rate-limit and self-check-unavailable alerts are sent at most once per
  hour. OK.
- Rule 10: every job path writes a `job:*` audit row (sent, skipped, blocked, failed or paused).
  Startup writes a demo-mode row (`app.py:_audit_startup`). OK.
- No double send: in-process overlap is prevented by `max_instances=1` (`poll.py:93`). Restarts
  are covered by the entity flags, the kv watermarks and the audit-row dedupe. OK.
- Prices: the templates contain no amounts, and the recipient comes from the stored `Client` row,
  never from LLM text. OK.
- LLM output: the only model reads are `SelfCheckResult.tone_polite` and
  `Classification.declined: bool`, both validated by their schemas. OK.
- Owner-only commands: `today`/`summary`/`report` live inside `handle_owner_message`, which runs
  after the webhook's owner-number and signature checks. OK.

### NIT
1. `core/proactive.py:124-135` (core-builder). The proactive sends never check
   `cfg.autonomy.acts_alone` for `reminder` / `follow_up`, so the "decide" step is implicit.
   `autonomy` is protected (`contracts/config.py:157`), so this cannot be changed at runtime today.
   Fix: in `_deliver`, return `skipped` plus an audit row when
   `{"reminder": "reminder", "followup": "follow_up"}[kind] not in cfg.autonomy.acts_alone`.
2. `core/owner_commands.py` summary/report blocks (core-builder). A Twilio retry of the same
   MessageSid re-sends the report and appends a second Sheets row. This NIT is still open from the
   branch review. Fix: start each block with
   `if msg.message_id and st.audit_rows(iid): return`.
3. `core/proactive.py:256-258` (core-builder). `_set_reminder_sent` writes the whole Booking row it
   read at the start of the tick. If the owner approves a cancel on the webhook thread during the
   tick, the stale `status="confirmed"` is written back. Fix: re-read the row with
   `get_booking`-style access, or update the flag column only (store `update_booking` takes the
   row; a `mark_reminded(id)` method would be better, but that is a contract change and can wait
   until after the demo).
4. Demo mode also compresses `reminder_hours_before` (24 h becomes `minutes_per_day` minutes). The
   daily summary stays on real time at SUMMARY_HOUR. Both are intended, and the owner can type
   `summary` on demand. Put this in the demo script, not in code.

## 2. Fit with master

- Routing order: after the merge, `today` / `summary` / `report` sit just after master's
  `if not msg.media:` fixed-command block and before onboarding, the explicit id, the replay
  guard, focus and the router. The router never sees them. None of them clash with
  `_YES`/`_NO`/`_SKIP`/`_PENDING` (`yes ok okay approve continue no decline reject stop skip
  pending tasks next ongoing`). OK.
- Replay guard: master's guard (`owner_commands.py` "replayed MessageSid") comes after the fixed
  commands, so it does not cover M4 commands (see NIT 2).
- Owner text layout: `OT.today_agenda/daily_summary/weekly_report` reuse master's `esc`,
  `safe_text`, `local` and `CLIP`, with no duplicate names after the merge. Master's `OT.commands()`
  menu does not list `today` / `summary` / `report`. **NIT 5 (core-builder):** add a
  "*Reports*" line to `OT.commands()`.
- Focus and the sid map: M4 alerts and reports go through `Ctx.alert`/`send_to_owner` and never
  create approvals or call `remember_sid`, so focus is not touched. **NIT 6 (core-builder):** the
  daily summary lists `#id` pending lines. A swipe-reply "yes" on the summary has no sid mapping,
  so it falls back to the focused task, which may be a different id. Fix: after sending the
  summary, call `owner_focus.remember_sid(st, sid, None)`-style "no task" mapping, or stop listing
  ids and just say "send *pending*".
- Toolbox and config refresh: `main()` builds one Toolbox (`_tools`). The webhook
  (`get_toolbox`) and `run_loop` share it, so master's `tools.config = res.config` after an M3
  apply reaches the scheduler jobs. Calendar now reads the live config per call
  (`tools/factory.py:16`). `tools.docs` is unused by M4. `GuardedMail` keeps the startup cfg, but
  its disclosure and rate fields are protected. OK.
- Store/contract clash, **at merge (runtime-builder + architect):**
  - master already has `Store.list_threads()` (no argument). M4 adds `list_threads(status=None)`,
    so after the auto-merge both `contracts/db.py:134,146` and `store/sqlite.py:83,227` define it
    twice. The later definition wins, so it works by accident. Keep only M4's signature.
  - M4's `get_state/set_state` duplicate master's `kv_get/kv_set` (same kv table). Keep both for
    now; the simplest fix is to make `get_state = kv_get` an alias. Not urgent.
- Pipeline: master did not touch `pipeline.py`. M4's `_stop_on_no` also feeds master's
  `owner_mail` filter (`owner_mail.py:46` skips `client_said_no`/`stopped`). M2d owner broadcasts
  never create `waiting_client` threads, so reply chasing cannot chase a broadcast. OK.
- act.py: M4's `ActionBlocked → tool_blocked` audit auto-merges with master's `owner_res`/sid map.
  OK.

## 3. Contract changes M4 adds
- `Classification.declined: bool = False` (additive, default false). Sound.
- `Store`: `get_client`, `update_booking`, `list_quotes(status)`, `list_documents`,
  `list_threads(status)`, `get_state`, `set_state`. All additive. `list_threads` collides with
  master's own (dedupe it at merge). `get_state`/`set_state` overlap with `kv_*`.
- Not a contract, but shared: `SystemClock(tz, demo)` and `GoogleCalendarClient(cfg_provider=)`
  both take optional arguments, so they stay backward compatible.
- `self_check(..., raise_on_error=False)` is a keyword with a default, so the M1 pipeline behaviour
  is unchanged.

## 4. Conflict resolution
- `docs/STATUS.md`: keep master's version (lead-owned) and copy in M4's row text and its 3
  decisions lines. Leave out the branch's "uncommitted / 409 tests / hours left" lines.
- `core/owner_commands.py`: imports = master's `owner_focus, owner_intent, owner_mail, owner_text
  as OT` + `from . import proactive`. Keep both regex sets (master's, then `_TODAY/_SUMMARY/_REPORT`)
  and master's `_LOCK` line. Keep master's body, and put M4's three blocks right after the
  `if not msg.media:` block, before `from backoffice import onboarding`. Drop M4's copy of `run()`,
  because master's `run()` is identical.
- `tests/fakes.py`: union of imports (`BusinessConfig, DemoMode`; `Booking, Client, Document, Quote,
  Thread`; `Classification, Extraction, ResearchResult, SelfCheckResult`). Keep both sides' fakes.
  This exact resolution gave 497 passed.

## 5. Recommendation and follow-ups
Merge now: tester does the conflicts above, then the lead commits.
- architect + runtime-builder: dedupe `list_threads` in `contracts/db.py` and `store/sqlite.py`
  (at merge). Optionally alias `get_state/set_state` to `kv_*`.
- core-builder: NIT 2 (replay guard on summary/report), NIT 5 (commands menu), NIT 6 (summary ids
  vs swipe), NIT 1 (acts_alone check), NIT 3 (reminder flag write).
- runtime-builder / docs-writer (M6): un-ignore `traces/writer.py` (.gitignore `traces/*` +
  `!traces/writer.py` + `!traces/__init__.py`). `app.main` imports it, so a fresh clone breaks.
- tester: after the merge, add one test for `summary` replay and one for `today` vs `_PENDING`
  routing.

---

# Round 2: merged m4-merge

Scope: `git diff` (uncommitted follow-ups on top of 472537d) and `git diff master` (whole merge vs
787ee7f). `PYTHONPATH=src;. python -m pytest -q`: **506 passed**.

**Verdict: 0 BLOCKING, 3 NIT. Merge to master: yes.**

## Follow-ups verified
- Replay guard (round-1 NIT 2): `core/owner_commands.py:159-161` returns early for
  `today`/`summary`/`report` when `audit_rows(iid)` already has rows. It does not check the bare sid,
  and it does not need to. Only onboarding audits under the bare sid, and these three commands are
  routed before onboarding. A replay carries the same body, so it can never have reached onboarding
  first. No webhook path audits under `whatsapp:<sid>` before `_handle` (the non-owner row uses a
  timestamp id, and `deliver_queue` is not keyed by sid), so a first delivery is never suppressed.
  `test_replayed_sid_sends_one_owner_message_and_one_sheets_row` covers this. OK.
- Menus (NIT 5): `owner_text.py:129,144` list the reports. OK.
- Summary ids (NIT 6): `owner_text.py:288-291` prints no `#id` and adds "Send *pending*". A bare yes
  now always goes through focus. `test_focus_mode_and_daily_summary_coexist` covers this. OK.
- acts_alone (NIT 1): `proactive.py:129-131` makes the decide step explicit before pause/send and
  writes a `job_*_skipped` audit row. OK.
- `_set_reminder_sent` (NIT 3): `proactive.py:259-267` re-reads the row and only flips the flag on a
  row that is still confirmed. Correct inside core, but see NIT A.
- `list_threads`: one definition in `contracts/db.py:134` and one in `store/sqlite.py:224`, with
  `status=None` and the no-arg callers unchanged. OK.
- conftest `delenv OWNER_WHATSAPP`: this does not hide an app bug. The only reader is
  `store/config_loader.py:19`, at call time and not at import. In production `app.build_toolbox`
  calls `load_dotenv()` itself, so behaviour matches. The leak comes from
  `tools/google_auth.py:8` (`load_dotenv` at import), which predates M4 (see NIT C). The tests that
  need the variable set it explicitly (`test_store.py:76`, `test_m3_merge_wiring.py:86`). OK.
- Tests are not weakened. The 3 changed summary asserts swap `#id in text` for the stricter
  `"Send *pending*" in text and #id not in text`. OK.

## Whole-branch fit (M4 vs M2d/M3)
- Routing order: pause/resume, then read-only fixed commands, then the report replay guard, then
  today/summary/report, then onboarding, then the explicit id, then the M2d replay guard, then focus,
  then the router. `today` does not match `_PENDING`, and `_PENDING`/`_YES`/`_NO` do not match the
  report words. OK.
- Pause: M4 owner reports still send while paused. This matches the M2d header in
  `owner_commands.py:3` ("Owner replies and alerts are not blocked by the pause flag"). Customer
  sends in `_deliver` check pause before the model call. OK.
- act.py and the sid map: M4 creates no approvals and calls no `remember_sid`, so there is no clash.
  OK.
- The scheduler uses the shared Toolbox, so after an M3 apply it reads the live `tools.config`
  (including `acts_alone`). `tools.docs` is unused by M4. OK.

## NIT
A. `scheduler/jobs.py:93-96` (runtime-builder). After a successful reminder send, the job writes the
   stale tick row back: `update_booking(b.model_copy(update={"reminder_sent": True}))`. That undoes
   the core NIT 3 fix. If a cancel lands during the self-check/send, `status` goes back to
   "confirmed". Fix: delete that block, because core `_set_reminder_sent` already sets the flag on
   the fresh row (keep `acted.append`).
B. `core/proactive.py:129-131` (core-builder). When reminder/follow_up is not in `acts_alone`,
   nothing is marked, so every tick writes another `job_*_skipped` row for the same entity. This
   cannot happen today (`autonomy` is protected, and the default config contains both). Fix: skip in
   `scheduler/jobs.py` before calling core, or dedupe on an existing skipped row.
C. `tools/google_auth.py:8` (integrations-builder, pre-existing). `load_dotenv` runs at import time.
   Fix: move it into `main()`/the CLI entry, because `app.build_toolbox` already loads it.
