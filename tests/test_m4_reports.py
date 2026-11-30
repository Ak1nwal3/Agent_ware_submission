"""M4 criterion 13: owner commands `today` / `summary` / `report`, fixed text, owner only.

Commands are handled by the M2 webhook (owner check) and by handle_owner_message directly here;
the reports go through `core.proactive` so the job watermarks are shared with the scheduler.
"""
from datetime import datetime, timedelta

import pytest
from fakes import (NOW, TZ, make_toolbox, pending_booking_approval, seed_booking, seed_client,
                   seed_document, seed_quote)

from backoffice.contracts.tools import OwnerInbound
from backoffice.core.owner_commands import handle_owner_message
from backoffice.scheduler.jobs import run_due

OTHER = "whatsapp:+2348999999999"


def say(tb, text):
    handle_owner_message(OwnerInbound(from_number=tb.config.trust.owner_whatsapp, body=text,
                                      received_at=NOW), tb)
    return tb.owner_fake.alerts[-1]


def today(y, m, d, hour):
    return datetime(y, m, d, hour, 0, tzinfo=TZ)


# ---- today ----------------------------------------------------------------------------------
def test_today_lists_confirmed_bookings_and_pending_count_without_an_llm_call():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=today(2026, 11, 30, 10), reminder_sent=True)
    seed_booking(tb.store, cid, start=today(2026, 11, 30, 15), status="cancelled")
    seed_booking(tb.store, cid, start=today(2026, 12, 1, 10))
    pending_booking_approval(tb)

    text = say(tb, "today")
    assert "*Today* - Mon 30 Nov" in text
    assert "10:00 Haircut - ada" in text
    assert "15:00" not in text                       # cancelled is not an active booking
    assert "12:00" not in text and "Tue" not in text.split("\n")[0]  # tomorrow is not today
    assert "*Waiting for you:* 1 approval" in text
    assert tb.mail.sent == [] and tb.fake_llm.seen == []


def test_today_with_nothing_booked():
    tb = make_toolbox()
    text = say(tb, "today")
    assert "No confirmed bookings." in text and "*Waiting for you:* 0 approvals" in text


# ---- summary / report -----------------------------------------------------------------------
def test_summary_sends_the_daily_text_and_sets_the_watermark():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=today(2026, 11, 30, 10), reminder_sent=True)
    seed_quote(tb.store, cid, sent_at=NOW - timedelta(hours=2))
    seed_document(tb.store)
    aid = pending_booking_approval(tb)

    text = say(tb, "summary")
    assert "Daily summary" in text
    assert "Bookings today: 1" in text and "Quotes sent: 1" in text and "Documents logged: 1" in text
    assert "Send *pending*" in text and f"#{aid}" not in text
    assert tb.store.get_state("last_daily_summary_at") == NOW.isoformat()
    assert tb.mail.sent == []

    say(tb, "summary")  # an explicit command may resend, but the watermark is already set
    assert tb.store.get_state("last_daily_summary_at") == NOW.isoformat()


def test_report_sends_the_weekly_text_appends_the_sheet_and_sets_the_watermark():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=NOW - timedelta(days=1))
    seed_quote(tb.store, cid, sent_at=NOW - timedelta(days=2), status="won")
    seed_document(tb.store, date=(NOW - timedelta(days=1)).date().isoformat())

    text = say(tb, "report")
    assert "Weekly report" in text
    for line in ("Bookings: 1", "Quotes sent: 1", "Quotes won: 1", "Documents logged: 1"):
        assert line in text
    rows = [c[1] for c in tb.tool_calls("sheets.append_row")]
    assert len(rows) == 1 and rows[0]["tab"] == "report"
    assert tb.store.get_state("last_weekly_report_at") == NOW.isoformat()
    assert tb.mail.sent == []


# ---- owner only (M2 webhook) -----------------------------------------------------------------
def test_non_owner_via_a_signed_webhook_gets_no_command(monkeypatch):
    pytest.importorskip("multipart")
    from fakes import make_app_client, make_twilio_toolbox, owner_form, post_signed

    tb, send, spy = make_twilio_toolbox()
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=today(2026, 11, 30, 10), reminder_sent=True)
    client = make_app_client(tb, monkeypatch)

    assert post_signed(client, owner_form("pause", from_=OTHER)).status_code == 200
    assert not tb.store.is_paused() and send.sent == []
    assert post_signed(client, owner_form("today", from_=OTHER)).status_code == 200
    assert post_signed(client, owner_form("summary", from_=OTHER)).status_code == 200
    assert send.sent == [] and tb.mail.sent == []
    assert tb.store.get_state("last_daily_summary_at") is None
    assert any("non_owner_command" in r.flags for r in tb.store.audit_rows())


# ---- scheduler daily text ------------------------------------------------------------------
def test_run_due_daily_text_counts_seeded_rows(monkeypatch):
    monkeypatch.setenv("SUMMARY_HOUR", str(NOW.hour))
    tb = make_toolbox()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=today(2026, 11, 30, 10), reminder_sent=True)
    seed_booking(tb.store, cid, start=today(2026, 11, 30, 12), service="Braids", reminder_sent=True)
    seed_quote(tb.store, cid, sent_at=NOW - timedelta(hours=1))
    seed_document(tb.store)
    aid = pending_booking_approval(tb)

    jobs = run_due(tb, NOW)
    assert f"daily:{NOW.date().isoformat()}" in jobs
    text = tb.owner_fake.alerts[-1]
    assert "Daily summary" in text
    assert "Bookings today: 2" in text and "Quotes sent: 1" in text and "Documents logged: 1" in text
    assert "Send *pending*" in text and f"#{aid}" not in text
    assert tb.mail.sent == []
