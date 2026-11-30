"""M4 criteria 2-6, 9-12: one scheduler tick, idempotent, pause/rate-limit/failure safe.

`run_due(tools, now)` selects due rows and calls core.proactive once per entity; it only reports
job keys for acted outcomes and never raises. No network: fake mail/calendar/sheets/owner + SQLite.
"""
from datetime import datetime, timedelta

import pytest
from fakes import (NOW, TZ, FakeClock, make_toolbox, pending_booking_approval, seed_booking, seed_client,
                   seed_document, seed_quote, seed_thread, suppress_owner_reports)

from backoffice.contracts.config import DemoMode
from backoffice.scheduler.jobs import run_due
from backoffice.store.sqlite import SqliteStore


def reminder_tb(offset: timedelta = timedelta(hours=12), **kw):
    tb = make_toolbox()
    cid = seed_client(tb.store)
    b = seed_booking(tb.store, cid, start=NOW + offset, **kw)
    suppress_owner_reports(tb.store, NOW)
    return tb, b


def stored_booking(tb):
    return tb.store.bookings_between(NOW - timedelta(days=7), NOW + timedelta(days=7))[0]


def has_amount(text: str) -> bool:
    return any(token in text for token in ("NGN", "5,000", "5000", "15,000"))


# ---- appointment reminders -------------------------------------------------------------------
def test_reminder_sends_once_inside_the_window_with_disclosure_and_no_price():
    tb, b = reminder_tb()
    assert run_due(tb, NOW) == [f"reminder:{b.id}"]
    assert len(tb.mail.sent) == 1
    m = tb.mail.sent[0]
    assert m["to"] == "ada@example.org"
    assert m["thread_id"] is None
    assert "Reminder: Haircut" in m["subject"]
    assert tb.config.ai_disclosure in m["body"] and tb.config.signature in m["body"]
    assert not has_amount(m["body"])
    assert stored_booking(tb).reminder_sent is True
    assert run_due(tb, NOW) == []  # idempotent: the flag is the second line of defence
    assert len(tb.mail.sent) == 1


@pytest.mark.parametrize("offset,status,reminded", [
    (timedelta(hours=-1), "confirmed", False),   # past
    (timedelta(hours=12), "cancelled", False),   # cancelled
    (timedelta(hours=12), "moved", False),       # moved
    (timedelta(hours=12), "confirmed", True),    # already reminded
])
def test_reminder_skips_past_cancelled_moved_and_already_reminded(offset, status, reminded):
    tb, _ = reminder_tb(offset, status=status, reminder_sent=reminded)
    assert run_due(tb, NOW) == []
    assert tb.mail.sent == []
    assert stored_booking(tb).reminder_sent is reminded


def test_booking_outside_the_reminder_window_is_not_reminded_yet():
    tb, _ = reminder_tb(timedelta(hours=30))
    assert run_due(tb, NOW) == [] and tb.mail.sent == []
    assert stored_booking(tb).reminder_sent is False


def test_reminder_without_a_client_email_is_handled_without_looping():
    tb = make_toolbox()
    cid = seed_client(tb.store, email="", name="Ada")
    b = seed_booking(tb.store, cid, start=NOW + timedelta(hours=12))
    suppress_owner_reports(tb.store, NOW)
    assert run_due(tb, NOW) == []
    assert tb.mail.sent == []
    assert stored_booking(tb).reminder_sent is True
    assert run_due(tb, NOW) == [] and tb.mail.sent == []
    assert [r.decision for r in tb.store.audit_rows(f"job:reminder:{b.id}")].count("job_reminder_skipped") == 1


# ---- reply chasing --------------------------------------------------------------------------
def chase_tb(days_ago: int = 4, **kw):
    tb = make_toolbox()
    cid = seed_client(tb.store)
    t = seed_thread(tb.store, "g-chase", cid, last_activity=NOW - timedelta(days=days_ago), **kw)
    suppress_owner_reports(tb.store, NOW)
    return tb, t


def test_reply_chasing_sends_one_then_two_and_never_a_third():
    tb, t = chase_tb()
    assert run_due(tb, NOW) == [f"followup:thread:{t.id}"]
    assert len(tb.mail.sent) == 1
    m = tb.mail.sent[0]
    assert m["to"] == "ada@example.org" and m["thread_id"] == "g-chase"
    assert tb.config.ai_disclosure in m["body"] and not has_amount(m["body"])
    th = tb.store.get_thread("g-chase")
    assert th.follow_ups_sent == 1 and th.last_activity == NOW
    assert run_due(tb, NOW) == [] and len(tb.mail.sent) == 1  # no double send on the next tick

    tb.clock.set_now(NOW + timedelta(days=4))
    assert run_due(tb) == [f"followup:thread:{t.id}"]
    th = tb.store.get_thread("g-chase")
    assert th.follow_ups_sent == 2 and th.last_activity == NOW + timedelta(days=4)

    tb.clock.set_now(NOW + timedelta(days=8))  # rule 7 hard cap: max 2
    assert [j for j in run_due(tb) if j.startswith("followup")] == []
    assert len(tb.mail.sent) == 2


def test_sent_quote_on_the_thread_excludes_it_from_reply_chasing():
    tb, t = chase_tb()
    seed_quote(tb.store, t.client_id, thread_id=t.id, sent_at=NOW)  # not due yet
    assert run_due(tb, NOW) == []
    assert tb.mail.sent == []


# ---- quote chasing --------------------------------------------------------------------------
def quote_tb(follow_ups_sent: int = 0):
    tb = make_toolbox()
    cid = seed_client(tb.store)
    t = seed_thread(tb.store, "g-quote", cid, last_activity=NOW - timedelta(days=4))
    q = seed_quote(tb.store, cid, thread_id=t.id, sent_at=NOW - timedelta(days=4),
                   follow_ups_sent=follow_ups_sent)
    suppress_owner_reports(tb.store, NOW)
    return tb, t, q


def test_quote_chasing_sends_one_followup_then_caps_at_two():
    tb, t, q = quote_tb()
    assert run_due(tb, NOW) == [f"followup:quote:{q.id}"]
    assert len(tb.mail.sent) == 1
    m = tb.mail.sent[0]
    assert m["thread_id"] == "g-quote" and "quote I sent" in m["body"]
    assert tb.config.ai_disclosure in m["body"] and not has_amount(m["body"])
    assert tb.store.list_quotes()[0].follow_ups_sent == 1
    assert run_due(tb, NOW) == [] and len(tb.mail.sent) == 1  # same `now`: no double chase

    tb.clock.set_now(NOW + timedelta(days=4))
    assert run_due(tb) == [f"followup:quote:{q.id}"]
    assert tb.store.list_quotes()[0].follow_ups_sent == 2

    tb.clock.set_now(NOW + timedelta(days=8))
    assert [j for j in run_due(tb) if j.startswith("followup")] == []
    assert len(tb.mail.sent) == 2


def test_quote_spacing_watermark_blocks_a_second_chase_in_the_same_period():
    tb, _, q = quote_tb()
    assert run_due(tb, NOW) == [f"followup:quote:{q.id}"]
    th = tb.store.get_thread("g-quote")
    th.last_activity = NOW - timedelta(days=4)  # pretend the post-send touch did not stick
    tb.store.upsert_thread(th)
    assert run_due(tb, NOW) == []
    assert len(tb.mail.sent) == 1
    assert tb.store.list_quotes()[0].follow_ups_sent == 1


# ---- demo mode ------------------------------------------------------------------------------
def test_demo_clock_makes_a_six_minute_old_thread_due():
    tb = make_toolbox(clock=FakeClock(NOW, demo=DemoMode(enabled=True, minutes_per_day=2)))
    cid = seed_client(tb.store)
    seed_thread(tb.store, "g-demo", cid, last_activity=NOW - timedelta(minutes=6))
    suppress_owner_reports(tb.store, NOW)
    jobs = run_due(tb, NOW)
    assert jobs == ["followup:thread:1"] and len(tb.mail.sent) == 1


def test_real_clock_does_not_chase_a_six_minute_old_thread():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    seed_thread(tb.store, "g-real", cid, last_activity=NOW - timedelta(minutes=6))
    suppress_owner_reports(tb.store, NOW)
    assert run_due(tb, NOW) == [] and tb.mail.sent == []


# ---- pause ----------------------------------------------------------------------------------
def test_pause_blocks_every_customer_job_and_resume_sends_each_entity_once():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    b = seed_booking(tb.store, cid, start=NOW + timedelta(hours=12))
    t = seed_thread(tb.store, "g-pause", cid, last_activity=NOW - timedelta(days=4))
    suppress_owner_reports(tb.store, NOW)
    tb.store.set_paused(True)

    assert run_due(tb, NOW) == []
    assert tb.mail.sent == []
    assert stored_booking(tb).reminder_sent is False
    th = tb.store.get_thread("g-pause")
    assert th.follow_ups_sent == 0 and th.last_activity == NOW - timedelta(days=4)

    tb.store.set_paused(False)
    assert set(run_due(tb, NOW)) == {f"reminder:{b.id}", f"followup:thread:{t.id}"}
    assert len(tb.mail.sent) == 2
    assert run_due(tb, NOW) == [] and len(tb.mail.sent) == 2


def test_owner_daily_summary_still_sent_while_paused(monkeypatch):
    monkeypatch.setenv("SUMMARY_HOUR", str(NOW.hour))
    tb = make_toolbox()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())
    tb.store.set_paused(True)
    jobs = run_due(tb, NOW)
    assert f"daily:{NOW.date().isoformat()}" in jobs
    assert any("Daily summary" in a for a in tb.owner_fake.alerts)
    assert tb.mail.sent == []


# ---- rate limit -----------------------------------------------------------------------------
def test_rate_limit_blocks_the_job_without_marking_it_handled_or_alerting_twice():
    tb, b = reminder_tb()
    for _ in range(tb.config.email_rate_limit_per_hour):
        tb.store.record_email_sent(NOW - timedelta(minutes=5))
    assert run_due(tb, NOW) == []
    assert tb.mail.sent == []
    assert stored_booking(tb).reminder_sent is False
    limit_alerts = [a for a in tb.owner_fake.alerts if "email limit" in a.lower()]
    assert len(limit_alerts) == 1

    assert run_due(tb, NOW) == []
    assert len([a for a in tb.owner_fake.alerts if "email limit" in a.lower()]) == 1
    assert tb.mail.sent == []


def test_under_the_rate_limit_the_reminder_sends():
    tb, b = reminder_tb()
    for _ in range(tb.config.email_rate_limit_per_hour - 1):
        tb.store.record_email_sent(NOW - timedelta(minutes=5))
    assert run_due(tb, NOW) == [f"reminder:{b.id}"]
    assert len(tb.mail.sent) == 1


# ---- failure: retry once, then audit + alert, never a loop -----------------------------------
def test_send_failure_is_retried_once_then_alerts_and_marks_handled():
    tb, _ = reminder_tb()
    tb.mail.fail_next_send = 2
    assert run_due(tb, NOW) == []
    sends = [c for c in tb.calls if c[0] == "gmail.send"]
    assert len(sends) == 2 and all(c[2] == "ERROR" for c in sends)  # one retry, then give up
    assert tb.mail.sent == []
    assert stored_booking(tb).reminder_sent is True  # handled: no retry loop
    assert any("could not be sent" in a for a in tb.owner_fake.alerts)
    assert any(r.decision == "job_reminder_failed" for r in tb.store.audit_rows(f"job:reminder:{stored_booking(tb).id}"))

    assert run_due(tb, NOW) == []
    assert len([c for c in tb.calls if c[0] == "gmail.send"]) == 2


def test_single_send_failure_is_retried_and_succeeds():
    tb, b = reminder_tb()
    tb.mail.fail_next_send = 1
    assert run_due(tb, NOW) == [f"reminder:{b.id}"]
    assert len(tb.mail.sent) == 1 and stored_booking(tb).reminder_sent is True


# ---- daily summary --------------------------------------------------------------------------
def test_daily_summary_due_once_with_counts_and_watermark(monkeypatch):
    monkeypatch.setenv("SUMMARY_HOUR", str(NOW.hour))
    tb = make_toolbox()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=datetime(2026, 11, 30, 10, 0, tzinfo=TZ), reminder_sent=True)
    seed_booking(tb.store, cid, start=datetime(2026, 11, 30, 12, 0, tzinfo=TZ), service="Braids",
                 reminder_sent=True)
    seed_quote(tb.store, cid, sent_at=NOW - timedelta(hours=2))
    seed_document(tb.store)
    aid = pending_booking_approval(tb)
    n = len(tb.owner_fake.alerts)

    assert run_due(tb, NOW) == [f"daily:{NOW.date().isoformat()}"]
    assert len(tb.owner_fake.alerts) == n + 1
    text = tb.owner_fake.alerts[-1]
    assert "Daily summary" in text
    assert "Bookings today: 2" in text and "Quotes sent: 1" in text and "Documents logged: 1" in text
    assert "Waiting for you:* 1" in text and "Send *pending*" in text and f"#{aid}" not in text
    assert tb.store.get_state("last_daily_summary_at") == NOW.isoformat()

    assert run_due(tb, NOW) == []  # same business day: duplicate suppressed
    assert len(tb.owner_fake.alerts) == n + 1


@pytest.mark.parametrize("watermark", [None, "", "not-a-date", "2026-13-99T00:00:00"])
def test_daily_summary_sends_with_missing_or_garbage_watermark(monkeypatch, watermark):
    monkeypatch.setenv("SUMMARY_HOUR", str(NOW.hour))
    tb = make_toolbox()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())
    if watermark is not None:
        tb.store.set_state("last_daily_summary_at", watermark)
    assert f"daily:{NOW.date().isoformat()}" in run_due(tb, NOW)
    assert any("Daily summary" in a for a in tb.owner_fake.alerts)


def test_daily_summary_not_due_before_the_summary_hour(monkeypatch):
    monkeypatch.setenv("SUMMARY_HOUR", "18")
    tb = make_toolbox()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())
    assert run_due(tb, NOW) == []
    assert tb.owner_fake.alerts == []


# ---- weekly report --------------------------------------------------------------------------
def weekly_tb():
    tb = make_toolbox()
    tb.store.set_state("last_daily_summary_at", NOW.isoformat())
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=NOW - timedelta(days=1))  # Sunday, in the week, in the past
    seed_quote(tb.store, cid, sent_at=NOW - timedelta(days=2), status="won")
    seed_document(tb.store, date=(NOW - timedelta(days=1)).date().isoformat())
    pending_booking_approval(tb)
    seed_thread(tb.store, "g-open", cid, status="waiting_owner", last_activity=NOW - timedelta(days=2))
    return tb


def weekly_env(monkeypatch):
    monkeypatch.setenv("REPORT_HOUR", str(NOW.hour))
    monkeypatch.setenv("REPORT_WEEKDAY", str(NOW.weekday()))


def weekly_key(now=NOW) -> str:
    iso = now.isocalendar()
    return f"weekly:{iso.year}-W{iso.week:02d}"


def test_weekly_report_due_once_with_counts_sheet_row_and_watermark(monkeypatch):
    weekly_env(monkeypatch)
    tb = weekly_tb()
    n = len(tb.owner_fake.alerts)

    assert run_due(tb, NOW) == [weekly_key()]
    assert len(tb.owner_fake.alerts) == n + 1
    text = tb.owner_fake.alerts[-1]
    assert "Weekly report" in text
    for line in ("Bookings: 1", "Quotes sent: 1", "Quotes won: 1", "Documents logged: 1",
                 "Open issues: 2"):
        assert line in text
    rows = [c[1] for c in tb.tool_calls("sheets.append_row")]
    assert len(rows) == 1 and rows[0]["tab"] == "report"
    assert rows[0]["row"] == ["2026-11-30", 1, 1, 1, 1, 2]
    assert tb.store.get_state("last_weekly_report_at") == NOW.isoformat()

    assert run_due(tb, NOW) == []  # same day: no second report
    assert len(tb.owner_fake.alerts) == n + 1 and len(tb.tool_calls("sheets.append_row")) == 1


class BoomSheets:
    def append_row(self, tab, row):
        raise RuntimeError("sheets down")

    def update_cell(self, tab, row_ref, column, value):
        raise RuntimeError("sheets down")


def test_weekly_report_survives_a_raising_sheets_call(monkeypatch):
    weekly_env(monkeypatch)
    tb = weekly_tb()
    tb.sheets = BoomSheets()
    assert run_due(tb, NOW) == [weekly_key()]
    assert any("Weekly report" in a for a in tb.owner_fake.alerts)
    rows = [r for r in tb.store.audit_rows() if r.tool_called == "sheets.append_row"]
    assert rows and "RuntimeError" in rows[-1].result


def test_weekly_report_while_paused_still_messages_the_owner(monkeypatch):
    weekly_env(monkeypatch)
    tb = weekly_tb()
    tb.store.set_paused(True)
    assert run_due(tb, NOW) == [weekly_key()]
    assert any("Weekly report" in a for a in tb.owner_fake.alerts)
    rows = [r for r in tb.store.audit_rows() if r.tool_called == "sheets.append_row"]
    assert rows and "blocked: paused" in rows[-1].result


# ---- restart idempotency --------------------------------------------------------------------
def test_run_once_polls_then_runs_one_due_tick():
    from backoffice.scheduler.poll import run_once

    tb, b = reminder_tb()
    processed, jobs = run_once(tb)
    assert processed == 0
    assert jobs == [f"reminder:{b.id}"]
    assert len(tb.mail.sent) == 1


def test_run_due_is_idempotent_after_reopening_the_store(tmp_path):
    path = tmp_path / "backoffice.db"
    store = SqliteStore(str(path))
    tb = make_toolbox(store=store, clock=FakeClock(NOW))
    cid = seed_client(store)
    b = seed_booking(store, cid, start=NOW + timedelta(hours=12))
    t = seed_thread(store, "g-persist", cid, last_activity=NOW - timedelta(days=4))
    suppress_owner_reports(store, NOW)

    assert set(run_due(tb, NOW)) == {f"reminder:{b.id}", f"followup:thread:{t.id}"}
    assert len(tb.mail.sent) == 2

    reopened = SqliteStore(str(path))
    tb2 = make_toolbox(store=reopened, clock=FakeClock(NOW))
    assert run_due(tb2, NOW) == []
    assert tb2.mail.sent == []
    assert [x.reminder_sent for x in reopened.bookings_between(NOW, NOW + timedelta(days=2))] == [True]
    assert reopened.get_thread("g-persist").follow_ups_sent == 1
    assert run_due(tb, NOW) == [] and len(tb.mail.sent) == 2


# ---- job isolation --------------------------------------------------------------------------
def test_run_due_isolates_a_raising_job_and_still_runs_the_others(monkeypatch):
    import backoffice.scheduler.jobs as jobs_mod

    tb, b = reminder_tb()
    t = seed_thread(tb.store, "g-iso", b.client_id, last_activity=NOW - timedelta(days=4))

    def boom(tools, now):
        raise RuntimeError("boom")

    monkeypatch.setattr(jobs_mod, "_JOBS",
                        (boom, jobs_mod.appointment_reminders, jobs_mod.reply_chasing))
    jobs = jobs_mod.run_due(tb, NOW)  # must not raise
    assert set(jobs) == {f"reminder:{b.id}", f"followup:thread:{t.id}"}
    assert len(tb.mail.sent) == 2


def test_run_due_never_raises_when_a_proactive_send_raises(monkeypatch):
    from backoffice.core import proactive

    monkeypatch.setenv("SUMMARY_HOUR", str(NOW.hour))
    tb, b = reminder_tb()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())

    def boom(*args, **kwargs):
        raise RuntimeError("proactive down")

    monkeypatch.setattr(proactive, "send_daily_summary", boom)
    jobs = run_due(tb, NOW)  # daily summary fails in isolation, the reminder still acts
    assert jobs == [f"reminder:{b.id}"]
    assert len(tb.mail.sent) == 1
    assert not any(j.startswith("daily:") for j in jobs)

