"""exec-p2 review round 1 fixes (docs/reviews/exec-p2.md: B1, B2, N1, N3-N8, N10) and the re-run cap.
Helpers come from test_outbox_p2. A crash is `Crash` (BaseException); a new process is a new executor._RUNNER with the
clock moved past the 10 min outbox lease."""
from __future__ import annotations

from fakes import as_web_owner

import re
import sqlite3
from datetime import timedelta

import pytest
from fakes import NOW, Crash, FakeOutboxStore, booking_item, seed_booking
from test_outbox_p2 import (ADA, BOLA, CANARY, SRC, X, Action, DocsAppendArgs, OutboxStep, OwnerNotifyArgs,
                            OwnerQueuedMessage, SheetsRowArgs, SqliteStore, _batch, alerts, book, cancel, crash_in_send,
                            entry, mk, reply, resume_as_new_process, run, seed_booking_with_event, stuck_rows)


def _poll_tb():
    from fakes import booking_script, mail_message
    tb = mk(booking_script())
    tb.mail.inbox.append(mail_message())
    tb.mail.sticky = True
    return tb


def _events(tb):
    return len(tb.tool_calls("calendar.create_event"))


# ---------------- B1: crash -> new runner -> poll_once (not execute)
def test_b1_crash_at_send_then_poll_alerts_once_never_resends(monkeypatch):
    from backoffice.scheduler.poll import poll_once
    tb = _poll_tb()
    crash_in_send(tb)  # the process dies inside gmail.send: the step is recorded `running`, the mail may have left
    with pytest.raises(Crash):
        poll_once(tb)
    assert _events(tb) == 1 and tb.mail.sent == []
    resume_as_new_process(monkeypatch, tb)
    poll_once(tb)
    row = _book_row(tb)
    assert row.status == "failed" and row.result.get("stuck") == "send_confirmation"
    assert _events(tb) == 1 and tb.mail.sent == [] and len(alerts(tb)) == 1 and len(stuck_rows(tb)) == 1
    assert not tb.store.outbox_list("running"), "no orphaned running row"
    n_llm = len(tb.fake_llm.seen)
    poll_once(tb)
    poll_once(tb)
    assert len(tb.fake_llm.seen) == n_llm, "a stuck input is final: no LLM call on later polls"
    assert _events(tb) == 1 and tb.mail.sent == [] and len(alerts(tb)) == 1 and len(stuck_rows(tb)) == 1


def _book_row(tb):
    return next(e for e in tb.store.outbox_list() if e.kind == "book")


def test_b1_crash_before_send_started_poll_resumes_and_sends_once(monkeypatch):
    from backoffice.scheduler.poll import poll_once
    tb = _poll_tb()
    tb.store.crash_at = ("send_confirmation", "running")  # died before the send began: safe to resume
    with pytest.raises(Crash):
        poll_once(tb)
    assert _events(tb) == 1 and tb.mail.sent == []
    resume_as_new_process(monkeypatch, tb)
    poll_once(tb)
    assert _book_row(tb).status == "done" and _events(tb) == 1 and len(tb.mail.sent) == 1
    assert len(alerts(tb)) == 1 and not tb.store.outbox_list("running")  # R3-B1: one sweep alert
    poll_once(tb)
    assert _events(tb) == 1 and len(tb.mail.sent) == 1


def test_b1_sweep_respects_lease_and_is_idempotent(monkeypatch):
    tb = mk()
    crash_in_send(tb)
    with pytest.raises(Crash):
        run(tb, book(tb))
    monkeypatch.setattr(X, "_RUNNER", "process-2", raising=False)
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=9))  # inside the lease: a live runner may still own it
    assert X.sweep_orphans(tb) == 0 and alerts(tb) == [] and tb.store.outbox_list("running")
    tb.clock.set_now(tb.clock.now() + timedelta(minutes=2))
    assert X.sweep_orphans(tb) == 1 and X.sweep_orphans(tb) == 0
    assert len(alerts(tb)) == 1 and len(stuck_rows(tb)) == 1 and tb.mail.sent == []


def test_b1_sweep_leaves_idempotent_steps_resumable(monkeypatch):
    tb = mk()
    tb.store.crash_at = ("store_booking", "running")  # not an external step
    with pytest.raises(Crash):
        run(tb, book(tb))
    resume_as_new_process(monkeypatch, tb)
    assert X.sweep_orphans(tb) == 0
    assert len(alerts(tb)) == 1 and tb.store.outbox_list("running")  # alerted, still resumable


def test_b1_crash_at_idempotent_step_poll_resumes_and_completes(monkeypatch):
    from backoffice.scheduler.poll import poll_once
    tb = _poll_tb()
    tb.store.crash_at = ("store_booking", "running")  # confirmation already out, booking row not stored
    with pytest.raises(Crash):
        poll_once(tb)
    assert len(tb.mail.sent) == 1
    resume_as_new_process(monkeypatch, tb)
    poll_once(tb)
    row = _book_row(tb)
    assert row.status == "done" and row.attempts == 2 and not tb.store.outbox_list("running")
    assert _events(tb) == 1 and len(tb.mail.sent) == 1 and len(alerts(tb)) == 1 and stuck_rows(tb) == []
    assert "Do not reply to the customer again" in alerts(tb)[0]  # R3F-B1: the confirmation had already gone out
    assert len(tb.store.bookings_between(NOW, NOW.replace(year=2027))) == 1
    poll_once(tb)
    assert _events(tb) == 1 and len(tb.mail.sent) == 1


def test_stuck_key_returns_failed_stuck_without_any_effect(monkeypatch):
    tb = mk()
    a = reply(tb)
    crash_in_send(tb)
    with pytest.raises(Crash):
        run(tb, a)
    resume_as_new_process(monkeypatch, tb)
    run(tb, a)  # marks it stuck, one alert
    calls, llm, al = len(tb.calls), len(tb.fake_llm.seen), len(alerts(tb))
    o = run(tb, a)
    assert o.status == "failed" and o.reasons == ["stuck"]
    assert len(tb.calls) == calls and len(tb.fake_llm.seen) == llm and len(alerts(tb)) == al


# ---------------- B2: the owner-message claim is at-most-once
def test_b2_claim_refuses_any_existing_row_failed_or_running(monkeypatch):
    tb = mk()
    assert X.claim_message(tb, "SM-F") and not X.claim_message(tb, "SM-F")
    X.finish_message(tb, "SM-F", ok=False)
    assert not X.claim_message(tb, "SM-F"), "a failed message is not run again"
    assert X.claim_message(tb, "SM-C")
    resume_as_new_process(monkeypatch, tb)  # crashed under the old runner, lease long gone
    assert not X.claim_message(tb, "SM-C")
    assert X.claim_message(tb, "")  # no id: nothing to dedupe


def test_b2_claim_fails_open_on_store_error(monkeypatch):
    tb = mk()
    monkeypatch.setattr(tb.store, "outbox_get", lambda *a: (_ for _ in ()).throw(RuntimeError("db down")))
    assert X.claim_message(tb, "SM-E") is True  # Pause/Resume must still work


def _approve_then(tb, exc):
    """Run the owner's 'yes' (SM-2): the approval happens, then the process raises `exc`."""
    from test_m2d_owner_tasks import say
    from backoffice.core import owner_commands as OC
    real = OC._handle

    def h(m, t):
        real(m, t)
        raise exc
    OC._handle = h
    try:
        say(tb, "yes", mid="SM-2")
    finally:
        OC._handle = real


def test_b2_redelivered_yes_after_handle_raised_does_not_approve_next():
    from test_m2d_owner_tasks import dec, say, three
    tb = mk()
    a1, a2, a3 = three(tb)
    say(tb, "pending", mid="SM-1")
    _approve_then(tb, RuntimeError("died showing the next task"))
    assert dec(tb, a1) == "approved"
    say(tb, "yes", mid="SM-2")  # the provider redelivers the same sid
    assert dec(tb, a2) == dec(tb, a3) == "pending"


def test_b2_redelivered_yes_after_crash_and_new_runner_does_not_approve_next(monkeypatch):
    from test_m2d_owner_tasks import dec, say, three
    tb = mk()
    a1, a2, a3 = three(tb)
    say(tb, "pending", mid="SM-1")
    with pytest.raises(Crash):
        _approve_then(tb, Crash("died after the approval"))
    assert dec(tb, a1) == "approved"
    resume_as_new_process(monkeypatch, tb)
    say(tb, "yes", mid="SM-2")
    assert dec(tb, a2) == dec(tb, a3) == "pending"


# ---------------- N1: lease
def test_n1_takeover_needs_the_lease_across_two_connections(tmp_path):
    p = str(tmp_path / "lease.db")
    a, b = SqliteStore(p), SqliteStore(p)
    a.outbox_claim(entry("k"), "A")
    assert not b.outbox_claim(entry("k"), "B")[1]
    row, ok = b.outbox_claim(entry("k").model_copy(update={"updated_at": NOW + timedelta(minutes=10)}), "B")
    assert ok and row.runner == "B" and row.attempts == 2


# ---------------- N3
@as_web_owner
def test_n3_replayed_recipients_go_to_already_not_sent():
    tb = mk()
    r = [f"c{i}@example.org" for i in range(3)]
    it = booking_item(id="approval:7", sender="owner")
    o1 = X.execute(_batch(tb, r), tb, item=it)
    assert o1.result["sent"] == r and o1.result["already"] == []
    o2 = X.execute(_batch(tb, r), tb, item=it)
    assert o2.result["sent"] == [] and o2.result["already"] == r and len(tb.mail.sent) == 3
    # the owner-facing text ("Nothing sent ... sent earlier") is asserted in test_m2d_owner_tasks test_19


# ---------------- N4
def test_n4_app_js_deletes_nonce_when_request_settles():
    js = (SRC / "monitor" / "web" / "app" / "app.js").read_text(encoding="utf-8")
    fn = js[js.index("function decide("):]
    fn = fn[:fn.index("/* ---------- shared row builders")]
    assert re.search(r"\.then\(function \(res\) \{\s*delete NONCES\[nk\];", fn), "delete before the result is read"


# ---------------- N5
def test_n5_same_day_reschedule_gets_a_new_reminder():
    from backoffice.core import proactive as P
    tb = mk()
    b = seed_booking_with_event(tb, 12)
    P.send_appointment_reminder(tb, b)
    assert len(tb.mail.sent) == 1
    b = tb.store.get_booking(b.id)
    b.start, b.end, b.reminder_sent = b.start + timedelta(hours=2), b.end + timedelta(hours=2), False  # same day, later
    tb.store.update_booking(b)
    P.send_appointment_reminder(tb, tb.store.get_booking(b.id))
    assert len(tb.mail.sent) == 2, "the new time must be announced"
    b.reminder_sent = False
    P.send_appointment_reminder(tb, b)  # same start again: a replay, not a third mail
    assert len(tb.mail.sent) == 2


# ---------------- N6
def test_n6_clients_row_key_is_the_email_not_the_timestamp():
    tb = mk()

    def row(ts, email=ADA):
        return Action(kind="sheets_row", origin="email", input_id="m1", args=SheetsRowArgs(
            tab="clients", row=["Ada", email, 1, "", "Haircut", ts]))
    o1, o2 = run(tb, row("2026-12-01 10:00")), run(tb, row("2026-12-01 10:01"))
    assert o1.key == o2.key and o2.replayed and len(tb.tool_calls("sheets.append_row")) == 1
    assert run(tb, row("2026-12-01 10:02", BOLA)).key != o1.key
    assert len(tb.tool_calls("sheets.append_row")) == 2


# ---------------- N7
@pytest.mark.parametrize("status", [404, 410])
def test_n7_cancel_event_gone_is_success_no_alert(status):
    class Gone(Exception):
        resp = type("R", (), {"status": status})()
    tb = mk()
    b = seed_booking_with_event(tb)

    def gone(event_id):
        raise Gone("deleted")
    tb.cal.cancel_event = gone
    o = run(tb, cancel(tb, b))
    assert o.status == "done" and alerts(tb) == []
    assert tb.store.get_booking(b.id).status == "cancelled" and len(tb.mail.sent) == 1


def test_n7_other_cancel_errors_still_fail_and_alert():
    tb = mk()
    b = seed_booking_with_event(tb)
    tb.cal.fail_cancel = 2
    o = run(tb, cancel(tb, b))
    assert o.status != "done" and alerts(tb) and tb.mail.sent == []
    assert tb.store.get_booking(b.id).status == "confirmed"


# ---------------- N8
def _raw(p):
    with sqlite3.connect(p) as c:
        return " ".join(str(v) for r in c.execute("SELECT * FROM outbox") for v in r)


def test_n8_redaction_keeps_rows_parseable_and_masks_leaves(tmp_path):
    p = tmp_path / "n8.db"
    st = SqliteStore(str(p))
    st.outbox_claim(entry(), "p1")
    e = st.outbox_get("k1")
    e.result = {"note": 'api_key=abc123def", "x": "y', "n": [f"Bearer {CANARY}", {"deep": f"token: {CANARY}"}], "i": 5}
    e.steps = [OutboxStep(name="s", state="done", value={"a": 'password=hunter2"}', "b": CANARY}, at=NOW)]
    st.outbox_save(e)
    got = SqliteStore(str(p)).outbox_get("k1")  # json.loads on read must not raise
    assert got.result["i"] == 5 and got.steps[0].name == "s"
    blob = _raw(p)
    assert CANARY not in blob and "hunter2" not in blob and "abc123def" not in blob
    assert st.outbox_claim(entry(), "p1")[0].key == "k1"  # still claimable


def test_n8_snapshot_before_is_stored_verbatim(tmp_path):
    from backoffice.core.safety import redact_secrets
    long_id = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEF"
    assert redact_secrets(long_id) != long_id, "precondition: this value is redacted elsewhere"
    p = tmp_path / "snap.db"
    st = SqliteStore(str(p))
    st.outbox_claim(entry(), "p1")
    e = st.outbox_get("k1")
    e.steps = [OutboxStep(name="snapshot_before", state="done", value={"sheet_id": long_id}, at=NOW),
               OutboxStep(name="other", state="done", value={"sheet_id": long_id}, at=NOW)]
    st.outbox_save(e)
    steps = {s.name: s.value for s in SqliteStore(str(p)).outbox_get("k1").steps}
    assert steps["snapshot_before"] == {"sheet_id": long_id} and steps["other"] != {"sheet_id": long_id}


@pytest.mark.parametrize("act", [
    Action(kind="owner_notify", origin="owner", input_id="o1", args=OwnerNotifyArgs(text=f"key {CANARY} in mail")),
    Action(kind="docs_append", origin="owner", input_id="o1",
           args=DocsAppendArgs(doc="notes", heading=f"h {CANARY}", text=f"t {CANARY}")),
], ids=["owner_notify", "docs_append"])
def test_n8_action_json_free_text_is_redacted(tmp_path, act):
    p = tmp_path / "act.db"
    st = SqliteStore(str(p))
    st.outbox_claim(entry(action_json=act.model_dump_json()), "p1")
    st.outbox_save(st.outbox_get("k1"))  # also through the save path
    assert CANARY not in _raw(p)


# ---------------- N10
def test_n10_deliver_queued_send_raises_row_failed_and_retried():
    from fakes import FakeClock

    from backoffice.channels.queue_delivery import deliver_queued
    st, clock = FakeOutboxStore(":memory:"), FakeClock()
    mid = st.queue_owner_message(OwnerQueuedMessage(body="hello", created_at=NOW))

    def boom(body):
        raise RuntimeError("twilio down")
    assert deliver_queued(st, clock, boom) == 0
    assert st.outbox_get(f"ownerq:{mid}").status == "failed", "left running it would never be retried"
    assert st.pending_owner_messages(), "still queued, not marked delivered"
    sent = []
    assert deliver_queued(st, clock, lambda b: sent.append(b) or True) == 1 and sent == ["hello"]
    assert st.outbox_get(f"ownerq:{mid}").status == "done" and not st.pending_owner_messages()


# ---------------- re-run cap
def _row_with_attempts(tb, attempts, input_id="m1", status="failed"):
    e = entry(f"cap{attempts}{input_id}")
    e.input_id, e.kind = input_id, "book"
    tb.store.outbox_claim(e, "dead")
    r = tb.store.outbox_get(e.key)
    r.status, r.attempts = status, attempts
    tb.store.outbox_save(r)


def test_rerun_cap_gives_up_after_max_reruns_one_audit_row():
    from backoffice.scheduler.poll import MAX_RERUNS, poll_once
    tb = _poll_tb()
    _row_with_attempts(tb, MAX_RERUNS + 1)
    n = len(tb.fake_llm.seen)
    poll_once(tb)
    poll_once(tb)
    assert len(tb.fake_llm.seen) == n, "a capped input never reaches the pipeline"
    capped = [r for r in tb.store.audit_rows() if r.decision == "rerun_capped"]
    assert len(capped) == 1 and "gave up" in capped[0].result
    assert _events(tb) == 0 and tb.mail.sent == []


def test_rerun_cap_boundary_still_reruns_at_max():
    from backoffice.contracts.pipeline import InboundItem
    from backoffice.core.audit import audit
    from backoffice.scheduler.poll import MAX_RERUNS, poll_once
    tb = _poll_tb()
    _row_with_attempts(tb, MAX_RERUNS, status="running")
    audit(tb, InboundItem(id="m1", source="email", sender=ADA, subject="s", received_at=NOW), "classified", "llm", "", "")
    assert poll_once(tb) == 1, "attempts == MAX_RERUNS is not capped: the input runs again"
    assert [r for r in tb.store.audit_rows() if r.decision == "rerun_capped"] == []


def test_rerun_cap_shown_on_monitor_as_gave_up():
    from backoffice.monitor.views import outbox_attention
    tb = mk()
    _row_with_attempts(tb, 4)
    cards = outbox_attention(tb.store, NOW)
    assert len(cards) == 1 and cards[0]["status"] == "gave up after 4 attempts"
    _row_with_attempts(tb, 2, input_id="other")  # a plain failure below the cap is not shown
    assert len(outbox_attention(tb.store, NOW)) == 1
