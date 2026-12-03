"""exec-p2 review round 3 (R3-B1 email-row orphan alert, R3-N1 overridden-edit reply, R3-N2 per-input resume)."""
from __future__ import annotations

from fakes import as_web_owner

from datetime import timedelta

import pytest
from fakes import Crash, booking_item
from test_app_live import say_owner
from test_outbox_p2 import ADA, NOW, X, alerts, book, mk, resume_as_new_process, run
from test_outbox_p2_r2 import _events, _poll_tb
from test_outbox_p2_r3 import _approved_crash

from backoffice.contracts.db import OutboxEntry, OutboxStep
from backoffice.core.executor import Ctx, resume_unfinished
from backoffice.scheduler.poll import poll_once


def _crash_after_event(tb):
    tb.store.crash_at = ("send_confirmation", "running")
    with pytest.raises(Crash):
        poll_once(tb)
    assert _events(tb) == 1 and tb.mail.sent == []


def test_r3b1_read_email_one_alert_no_confirmation_no_rerun(monkeypatch):
    tb = _poll_tb()
    _crash_after_event(tb)
    tb.mail.sticky = False
    tb.mail.mark_read("m1")  # the owner opened it: the poll will never list it again
    resume_as_new_process(monkeypatch, tb)
    X.sweep_orphans(tb)
    assert len(alerts(tb)) == 1
    text = alerts(tb)[0]
    assert "interrupted while booking" in text and "A calendar event exists" in text and "already read" in text
    X.sweep_orphans(tb)
    poll_once(tb)
    assert len(alerts(tb)) == 1, "a second sweep and poll send nothing"
    assert tb.mail.sent == [] and _events(tb) == 1


def test_r3b1_unread_email_alert_once_and_poll_resumes(monkeypatch):
    tb = _poll_tb()
    _crash_after_event(tb)
    resume_as_new_process(monkeypatch, tb)
    X.sweep_orphans(tb)
    assert len(alerts(tb)) == 1
    X.sweep_orphans(tb)
    poll_once(tb)
    poll_once(tb)
    assert len(alerts(tb)) == 1 and len(tb.mail.sent) == 1 and _events(tb) == 1


@as_web_owner
def test_r3n1_overridden_edit_owner_sees_edit_not_sent(monkeypatch):
    tb = mk()
    ap = _approved_crash(tb)
    resume_as_new_process(monkeypatch, tb)
    say_owner(tb, f"{ap.id} 2 Please come at 3.", mid="e1")
    last = alerts(tb)[-1]
    assert "Your edit was not sent" in last and "reply sent" not in last
    assert tb.store.get_approval(ap.id).decision == "approved"
    assert len(tb.mail.sent) == 1 and "Please come at 3." not in tb.mail.sent[0]["body"]


def test_r3n2_resume_unfinished_scopes_to_its_input(monkeypatch):
    tb = mk()
    for iid in ("m1", "m2"):
        tb.store.crash_at = ("send_confirmation", "running")
        with pytest.raises(Crash):
            run(tb, book(tb, input_id=iid, start_h=24 if iid == "m1" else 48))
    resume_as_new_process(monkeypatch, tb)
    ctx = Ctx(booking_item(id="m1", sender=ADA), tb)
    rows, outs = resume_unfinished(tb, "m1", ctx)
    assert [r.input_id for r in rows] == ["m1"] and len(outs) == 1
    assert resume_unfinished(tb, "nope", Ctx(booking_item(id="nope", sender=ADA), tb)) is None
    assert any(e.input_id == "m2" and e.status != "done" for e in tb.store.outbox_list())


def test_r3fb1_confirmation_already_sent_alert_says_do_not_reply(monkeypatch):
    tb = _poll_tb()
    tb.store.crash_at = ("store_booking", "running")  # the confirmation is already out
    with pytest.raises(Crash):
        poll_once(tb)
    assert len(tb.mail.sent) == 1
    resume_as_new_process(monkeypatch, tb)  # a new runner, past the lease
    X.sweep_orphans(tb)
    assert len(alerts(tb)) == 1
    assert "Do not reply to the customer again" in alerts(tb)[0]
    assert "will send the confirmation" not in alerts(tb)[0]
    X.sweep_orphans(tb)
    assert len(alerts(tb)) == 1 and len(tb.mail.sent) == 1


def test_r3fb1_cancel_row_alert_has_no_calendar_event_and_no_reply_advice(monkeypatch):
    tb = mk()
    row = OutboxEntry(key="c1", kind="cancel", origin="email", input_id="m3", status="running", created_at=NOW, updated_at=NOW)
    tb.store.outbox_claim(row, "dead-runner")
    row = tb.store.outbox_get("c1")
    row.steps = [OutboxStep(name="append_row", state="done", value="r1", at=NOW)]
    tb.store.outbox_save(row)
    resume_as_new_process(monkeypatch, tb)
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=11))
    X.sweep_orphans(tb)
    assert len(alerts(tb)) == 1
    text = alerts(tb)[0]
    assert "append_row already happened" in text and "Check the monitor page" in text
    assert "calendar event" not in text.lower() and "reply" not in text.lower()
