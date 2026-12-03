"""exec-p2 review round 2 (R2-B1, B2, B3, N1, N2, N3): resume refused by lease / pause / rate limit, no-step rows
re-decided, approval-path orphan alert, capped-input alert, takeover refreshing updated_at, the "!done" filter."""
from __future__ import annotations

from fakes import as_web_owner, owner_scope

from datetime import datetime, timedelta

import pytest
from fakes import NOW, TZ, Crash, FakeOutboxStore, pending_booking_approval
from test_outbox_p2 import LEASE, X, alerts, book, crash_in_send, entry, mk, resume_as_new_process, run, stuck_rows
from test_outbox_p2_r2 import _book_row, _events, _poll_tb, _row_with_attempts

from backoffice.core.approvals import execute_approval
from backoffice.scheduler.poll import MAX_RERUNS, poll_once
from backoffice.store.sqlite import SqliteStore

LEASE_MIN = LEASE.seconds // 60


def outcomes(tb):
    return [r.decision for r in tb.store.audit_rows() if r.decision.startswith("outcome:")]


def fill_rate_limit(tb):
    for _ in range(tb.config.email_rate_limit_per_hour):
        tb.store.record_email_sent(tb.clock.now() - timedelta(minutes=5))


def advance(tb, **kw):
    tb.clock.set_now(tb.clock.now() + timedelta(**kw))


# ---------------- R2-B1: restart inside the lease
def test_b1_restart_within_lease_poll_is_paused_then_finishes_after_lease(monkeypatch):
    tb = _poll_tb()
    tb.store.crash_at = ("send_confirmation", "running")
    with pytest.raises(Crash):
        poll_once(tb)
    resume_as_new_process(monkeypatch)  # new runner, clock NOT moved past the lease
    advance(tb, minutes=3)
    poll_once(tb)
    assert "outcome:failed" not in outcomes(tb) and outcomes(tb)[-1] == "outcome:paused"
    assert _events(tb) == 1 and tb.mail.sent == [] and alerts(tb) == []
    advance(tb, minutes=LEASE_MIN)
    poll_once(tb)
    assert _book_row(tb).status == "done" and _events(tb) == 1 and len(tb.mail.sent) == 1 and len(alerts(tb)) == 1
    assert len(tb.store.bookings_between(NOW, NOW.replace(year=2027))) == 1


def test_b1_restart_within_lease_send_was_running_ends_stuck_one_alert(monkeypatch):
    tb = _poll_tb()
    crash_in_send(tb)
    with pytest.raises(Crash):
        poll_once(tb)
    resume_as_new_process(monkeypatch)
    advance(tb, minutes=3)
    poll_once(tb)
    assert "outcome:failed" not in outcomes(tb) and alerts(tb) == [] and tb.mail.sent == []
    advance(tb, minutes=LEASE_MIN)
    poll_once(tb)
    poll_once(tb)
    assert _book_row(tb).result.get("stuck") == "send_confirmation"
    assert len(alerts(tb)) == 1 and len(stuck_rows(tb)) == 1 and tb.mail.sent == [] and _events(tb) == 1


def test_b1_rate_limited_resume_is_retried_not_dropped(monkeypatch):
    tb = _poll_tb()
    tb.store.crash_at = ("send_confirmation", "running")
    with pytest.raises(Crash):
        poll_once(tb)
    resume_as_new_process(monkeypatch, tb)
    fill_rate_limit(tb)
    for _ in range(MAX_RERUNS + 2):  # many ticks while limited: no final failure, no cap, nothing sent
        poll_once(tb)
        advance(tb, minutes=1)
    assert "outcome:failed" not in outcomes(tb) and outcomes(tb)[-1] == "outcome:paused"
    assert tb.mail.sent == [] and _events(tb) == 1
    assert not [r for r in tb.store.audit_rows() if r.decision == "rerun_capped"]
    advance(tb, minutes=61)  # the hour passes
    poll_once(tb)
    assert _book_row(tb).status == "done" and len(tb.mail.sent) == 1 and _events(tb) == 1


# ---------------- R2-B2: a row with no done step is decided again
def test_b2_refused_before_first_step_slot_filled_is_not_booked():
    tb = _poll_tb()
    fill_rate_limit(tb)
    poll_once(tb)
    assert _events(tb) == 0 and outcomes(tb)[-1] == "outcome:paused"
    s = datetime(2026, 12, 1, 14, 0, tzinfo=TZ)
    tb.cal.busy.append((s, s + timedelta(minutes=45)))  # the owner fills the slot meanwhile
    advance(tb, hours=2)
    n_llm = len(tb.fake_llm.seen)
    poll_once(tb)
    assert len(tb.fake_llm.seen) > n_llm, "decided again, not resumed with a stale check"
    assert not tb.cal.events or not [e for e in tb.cal.events.values() if e.start < s + timedelta(minutes=45) and s < e.end]
    assert not any("Booked" in m["subject"] for m in tb.mail.sent)


# ---------------- R2-B3: approval path, crash after create_event
def _approved_crash(tb):
    aid = pending_booking_approval(tb)
    ap = tb.store.get_approval(aid)
    tb.store.crash_at = ("send_confirmation", "running")
    with pytest.raises(Crash):
        execute_approval(ap, tb)
    assert len(tb.tool_calls("calendar.create_event")) == 1 and tb.mail.sent == []
    return ap


def test_b3_approval_crash_after_event_one_alert_then_second_tap_completes(monkeypatch):
    tb = mk()
    with owner_scope(tb):
        ap = _approved_crash(tb)
    resume_as_new_process(monkeypatch, tb)
    X.sweep_orphans(tb)  # scheduler path: outside any owner scope
    assert len(alerts(tb)) == 1 and f"approval {ap.id}" in alerts(tb)[0] and "reply 1" in alerts(tb)[0]
    X.sweep_orphans(tb)
    assert len(alerts(tb)) == 1, "a second sweep sends nothing"
    assert tb.store.outbox_list("running"), "the row stays resumable"
    with owner_scope(tb):
        assert execute_approval(ap, tb).outcome == "acted"
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.mail.sent) == 1 and len(alerts(tb)) == 1


@as_web_owner
def test_b3_second_tap_within_lease_says_try_again_then_completes(monkeypatch):
    tb = mk()
    ap = _approved_crash(tb)
    resume_as_new_process(monkeypatch)
    advance(tb, minutes=2)
    r = execute_approval(ap, tb)
    assert r.outcome == "failed" and "try again in a few minutes" in r.detail
    assert tb.mail.sent == [] and len(tb.tool_calls("calendar.create_event")) == 1
    advance(tb, minutes=LEASE_MIN)
    assert execute_approval(ap, tb).outcome == "acted"
    assert len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1


# ---------------- R2-N1: refusals do not count; capped alert once
def test_n1_precheck_refusals_do_not_raise_attempts():
    tb = mk()
    a = book(tb)
    tb.store.set_paused(True)
    for _ in range(5):
        assert run(tb, a).status == "refused"
    row = tb.store.outbox_list()[0]
    assert row.status == "pending" and row.attempts == 0
    tb.store.set_paused(False)
    assert run(tb, a).status == "done" and tb.store.outbox_list()[0].attempts == 1


def test_n1_capped_input_sends_one_owner_alert():
    tb = _poll_tb()
    _row_with_attempts(tb, MAX_RERUNS + 1)
    for _ in range(3):
        poll_once(tb)
    assert len(alerts(tb)) == 1
    text = str(alerts(tb)[0])
    assert "Booking" in text and "m1" in text and "event" in text and "confirmation" in text
    assert tb.store.kv_get("rerun_capped:m1")


# ---------------- R2-N3: reply text
@as_web_owner
def test_n3_resume_reply_text_with_and_without_edit(monkeypatch):
    tb = mk()
    ap = _approved_crash(tb)
    resume_as_new_process(monkeypatch, tb)
    r = execute_approval(ap, tb, edit_text="Please come at 3.")
    assert r.outcome == "acted" and r.detail == "Resumed the interrupted action. Your edit was not sent."
    assert len(tb.mail.sent) == 1 and "Please come at 3." not in tb.mail.sent[0]["body"]


@as_web_owner
def test_resume_reply_text_without_edit(monkeypatch):
    tb = mk()
    ap = _approved_crash(tb)
    resume_as_new_process(monkeypatch, tb)
    assert execute_approval(ap, tb).detail == "Resumed the interrupted action."


@as_web_owner
def test_approval_resume_refused_by_pause_returns_held_text(monkeypatch):
    tb = mk()
    ap = _approved_crash(tb)
    resume_as_new_process(monkeypatch, tb)
    tb.store.set_paused(True)
    r = execute_approval(ap, tb)
    assert r.outcome == "paused" and "reply to this approval again" in r.detail and tb.mail.sent == []


# ---------------- store: "!done" filter, takeover refreshes updated_at
def _takeover_and_filter(st):
    for k in "abc":
        st.outbox_claim(entry(k), "p1")
    c = st.outbox_get("c")
    c.status = "done"
    st.outbox_save(c)
    assert {e.key for e in st.outbox_list("!done")} == {"a", "b"}
    assert {e.key for e in st.outbox_list("done")} == {"c"}
    late = entry("a").model_copy(update={"updated_at": NOW + LEASE})
    r, ok = st.outbox_claim(late, "p2")
    assert ok and r.updated_at == NOW + LEASE and st.outbox_get("a").updated_at == NOW + LEASE
    _, ok = st.outbox_claim(late.model_copy(update={"updated_at": NOW + LEASE + timedelta(minutes=1)}), "p3")
    assert not ok, "a third runner cannot take it over while the second works"


def test_fake_takeover_refreshes_updated_at_and_not_done_filter():
    _takeover_and_filter(FakeOutboxStore(":memory:"))


def test_sqlite_takeover_refreshes_updated_at_and_not_done_filter():
    _takeover_and_filter(SqliteStore(":memory:"))
