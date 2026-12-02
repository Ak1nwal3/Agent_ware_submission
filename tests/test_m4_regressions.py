"""M4 review regressions: B1 pause short-circuit, B2 self-check fault, B3 tool_blocked audit,
B4 same-tick double chase, B5 weekly confirmed-only bookings, plus the tone-LLM fault and the
flag-write-failure dedupe guards.

Each test drives the real `run_due` over fakes; only the model call / one core function is patched.
"""
from datetime import timedelta

import pytest
from fakes import (NOW, make_toolbox, seed_booking, seed_client, seed_quote, seed_thread,
                   suppress_owner_reports)

from backoffice.contracts.db import AuditRow
from backoffice.contracts.llm_steps import ActResult, SelfCheckResult
from backoffice.core import executor, proactive
from backoffice.scheduler.jobs import run_due


def reminder_tb():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    b = seed_booking(tb.store, cid, start=NOW + timedelta(hours=12))
    suppress_owner_reports(tb.store, NOW)
    return tb, b


def thread_tb():
    tb = make_toolbox()
    cid = seed_client(tb.store)
    t = seed_thread(tb.store, "g-reg", cid, last_activity=NOW - timedelta(days=4))
    suppress_owner_reports(tb.store, NOW)
    return tb, t


def stored_booking(tb):
    return tb.store.bookings_between(NOW, NOW + timedelta(days=2))[0]


def paused_audit(tb, input_id):
    return [r for r in tb.store.audit_rows(input_id) if r.decision == "job_paused"]


# ---- B1: pause short-circuits before any model/tool call ------------------------------------
def test_pause_makes_no_llm_or_mail_call_and_audits_job_paused():
    tb, b = reminder_tb()
    t = seed_thread(tb.store, "g-pause-b1", b.client_id, last_activity=NOW - timedelta(days=4))
    before = (stored_booking(tb).reminder_sent, t.follow_ups_sent, t.last_activity)
    tb.store.set_paused(True)

    assert run_due(tb, NOW) == []
    assert tb.calls == [] and tb.fake_llm.seen == []       # no self-check, no send, no alert
    assert tb.mail.sent == []
    assert (stored_booking(tb).reminder_sent, tb.store.get_thread("g-pause-b1").follow_ups_sent,
            tb.store.get_thread("g-pause-b1").last_activity) == before
    assert len(paused_audit(tb, f"job:reminder:{b.id}")) == 1
    assert len(paused_audit(tb, f"job:followup:thread:{t.id}")) == 1

    tb.store.set_paused(False)
    assert set(run_due(tb, NOW)) == {f"reminder:{b.id}", f"followup:thread:{t.id}"}
    assert len(tb.mail.sent) == 2                           # exactly one send per entity
    assert stored_booking(tb).reminder_sent is True
    assert tb.store.get_thread("g-pause-b1").follow_ups_sent == 1
    assert run_due(tb, NOW) == [] and len(tb.mail.sent) == 2  # not two


def test_send_functions_directly_while_paused_return_paused_and_audit():
    tb, b = reminder_tb()
    t = seed_thread(tb.store, "g-pause-direct", b.client_id, last_activity=NOW - timedelta(days=4))
    tb.store.set_paused(True)

    r1 = proactive.send_appointment_reminder(tb, stored_booking(tb))
    r2 = proactive.send_followup(tb, tb.store.get_thread("g-pause-direct"), None)
    assert r1.outcome == r2.outcome == "paused"
    assert tb.calls == [] and tb.fake_llm.seen == [] and tb.mail.sent == []
    assert paused_audit(tb, f"job:reminder:{b.id}") and paused_audit(tb, f"job:followup:thread:{t.id}")


# ---- B2: a self-check fault never drops the entity and alerts once --------------------------
@pytest.mark.parametrize("kind", ["reminder", "followup"])
def test_self_check_fault_keeps_the_entity_due_and_alerts_once(monkeypatch, kind):
    if kind == "reminder":
        tb, entity = reminder_tb()
        input_id = f"job:reminder:{entity.id}"
        expected_failure = "job_reminder_failed"
        still_pending = lambda: stored_booking(tb).reminder_sent is False
    else:
        tb, entity = thread_tb()
        input_id = f"job:followup:thread:{entity.id}"
        expected_failure = "job_followup_failed"
        still_pending = lambda: tb.store.get_thread("g-reg").follow_ups_sent == 0

    real = executor.self_check

    def boom(*args, **kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(executor, "self_check", boom)
    assert run_due(tb, NOW) == []
    assert run_due(tb, NOW) == []
    assert tb.mail.sent == [] and still_pending()
    decisions = [r.decision for r in tb.store.audit_rows(input_id)]
    assert expected_failure in decisions
    assert len([a for a in tb.owner_fake.alerts if "could not be checked" in a]) == 1

    monkeypatch.setattr(executor, "self_check", real)
    assert run_due(tb, NOW) == ([f"reminder:{entity.id}"] if kind == "reminder"
                                else [f"followup:thread:{entity.id}"])
    assert len(tb.mail.sent) == 1
    assert (stored_booking(tb).reminder_sent if kind == "reminder"
            else tb.store.get_thread("g-reg").follow_ups_sent == 1)


# ---- B3: ActionBlocked is a guard decision, not a tool failure ------------------------------
def test_rate_limited_send_is_audited_as_tool_blocked_not_tool_error():
    tb, b = reminder_tb()
    for _ in range(tb.config.email_rate_limit_per_hour):
        tb.store.record_email_sent(NOW - timedelta(minutes=5))
    assert run_due(tb, NOW) == [] and tb.mail.sent == []

    rows = tb.store.audit_rows(f"job:reminder:{b.id}")
    decisions = [r.decision for r in rows]
    assert "tool_blocked" in decisions and "tool_error" not in decisions
    row = next(r for r in rows if r.decision == "tool_blocked")
    assert row.tool_called == "gmail.send" and "rate_limited" in row.result


def blocked_row(reason: str) -> AuditRow:
    return AuditRow(time=NOW, input_id=f"job:reminder:{reason}", input="scheduler send",
                    decision="tool_blocked", tool_called="gmail.send",
                    result=f"ActionBlocked: {reason}", reason=f"send (blocked: {reason})")


def test_daily_report_failure_count_ignores_tool_blocked(monkeypatch):
    monkeypatch.setenv("SUMMARY_HOUR", str(NOW.hour))
    tb = make_toolbox()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())
    tb.store.append_audit(blocked_row("paused"))  # a pause is not a failure

    assert run_due(tb, NOW) == [f"daily:{NOW.date().isoformat()}"]
    text = tb.owner_fake.alerts[-1]
    assert "Daily summary" in text and "Failures: 0" in text


def test_weekly_report_failure_count_ignores_tool_blocked(monkeypatch):
    monkeypatch.setenv("REPORT_HOUR", str(NOW.hour))
    monkeypatch.setenv("REPORT_WEEKDAY", str(NOW.weekday()))
    tb = make_toolbox()
    tb.store.set_state("last_daily_summary_at", NOW.isoformat())
    tb.store.append_audit(blocked_row("rate_limited"))

    iso = NOW.isocalendar()
    assert run_due(tb, NOW) == [f"weekly:{iso.year}-W{iso.week:02d}"]
    text = tb.owner_fake.alerts[-1]
    assert "Weekly report" in text and "Failures: 0" in text


def test_a_real_tool_error_still_counts_as_a_failure(monkeypatch):
    monkeypatch.setenv("SUMMARY_HOUR", str(NOW.hour))
    tb = make_toolbox()
    tb.store.set_state("last_weekly_report_at", NOW.isoformat())
    tb.store.append_audit(AuditRow(time=NOW, input_id="job:reminder:boom", input="scheduler send",
                                   decision="tool_error", tool_called="gmail.send",
                                   result="RuntimeError: down", reason="send failed"))

    assert run_due(tb, NOW) == [f"daily:{NOW.date().isoformat()}"]
    assert "Failures: 1" in tb.owner_fake.alerts[-1]


# ---- B4: a failed quote chase must not become a reply chase in the same tick ----------------
def test_failed_quote_chase_does_not_double_chase_the_thread_in_the_same_tick(monkeypatch):
    tb = make_toolbox()
    cid = seed_client(tb.store)
    t = seed_thread(tb.store, "g-double", cid, last_activity=NOW - timedelta(days=4))
    q = seed_quote(tb.store, cid, thread_id=t.id, sent_at=NOW - timedelta(days=4))
    suppress_owner_reports(tb.store, NOW)
    calls = []

    def fake_send_followup(tools, thread, quote=None):
        calls.append((thread.id, None if quote is None else quote.id))
        if quote is not None:  # the stopped/bloked quote path: no send, quote closed
            quote.status = "stopped"
            tools.store.upsert_quote(quote)
            return ActResult(outcome="failed", detail="quote follow-up failed")
        return ActResult(outcome="failed", detail="thread follow-up must not be tried")

    monkeypatch.setattr(proactive, "send_followup", fake_send_followup)
    assert run_due(tb, NOW) == []
    assert calls == [(t.id, q.id)]                 # quote once, NEVER (thread, None)
    assert tb.mail.sent == []
    assert tb.store.list_quotes()[0].status == "stopped"


# ---- B5: weekly bookings count only confirmed rows ------------------------------------------
def test_weekly_report_counts_only_confirmed_bookings(monkeypatch):
    monkeypatch.setenv("REPORT_HOUR", str(NOW.hour))
    monkeypatch.setenv("REPORT_WEEKDAY", str(NOW.weekday()))
    tb = make_toolbox()
    tb.store.set_state("last_daily_summary_at", NOW.isoformat())
    cid = seed_client(tb.store)
    seed_booking(tb.store, cid, start=NOW - timedelta(days=1))                    # confirmed
    seed_booking(tb.store, cid, start=NOW - timedelta(days=2), status="cancelled")
    seed_booking(tb.store, cid, start=NOW - timedelta(days=3), status="moved")

    iso = NOW.isocalendar()
    assert run_due(tb, NOW) == [f"weekly:{iso.year}-W{iso.week:02d}"]
    text = tb.owner_fake.alerts[-1]
    assert "Weekly report" in text and "Bookings: 1" in text
    row = tb.tool_calls("sheets.append_row")[0][1]["row"]
    assert row[1] == 1



# ---- tone-LLM fault (not a self-check mock): the entity stays due --------------------------
@pytest.mark.parametrize("kind", ["reminder", "followup"])
def test_tone_llm_fault_keeps_the_entity_due_and_alerts_once(monkeypatch, kind):
    if kind == "reminder":
        tb, entity = reminder_tb()
        input_id = f"job:reminder:{entity.id}"
        failure = "job_reminder_failed"
        expected = f"reminder:{entity.id}"
        pending = lambda: stored_booking(tb).reminder_sent is False
        done = lambda: stored_booking(tb).reminder_sent is True
    else:
        tb, entity = thread_tb()
        input_id = f"job:followup:thread:{entity.id}"
        failure = "job_followup_failed"
        expected = f"followup:thread:{entity.id}"
        pending = lambda: tb.store.get_thread("g-reg").follow_ups_sent == 0
        done = lambda: tb.store.get_thread("g-reg").follow_ups_sent == 1

    llm, real = tb.llm, tb.llm.complete

    def complete(system, user, schema, images=None):
        if schema is SelfCheckResult:  # only the tone call fails; everything else still works
            raise RuntimeError("tone model down")
        return real(system, user, schema, images)

    monkeypatch.setattr(llm, "complete", complete)
    assert run_due(tb, NOW) == []
    assert run_due(tb, NOW) == []
    assert tb.mail.sent == [] and pending()
    rows = tb.store.audit_rows(input_id)
    failed = [r for r in rows if r.decision == failure]
    assert failed and "self-check unavailable" in failed[0].result
    assert len([a for a in tb.owner_fake.alerts if "could not be checked" in a]) == 1

    monkeypatch.setattr(llm, "complete", real)
    assert run_due(tb, NOW) == [expected]
    assert len(tb.mail.sent) == 1 and done()


# ---- flag/counter write failure: the audit row is the dedupe backstop -------------------------
def test_reminder_flag_write_failure_still_sends_once_and_dedupes(monkeypatch):
    tb, b = reminder_tb()

    def boom(booking):
        raise RuntimeError("db write failed")

    real = tb.store.update_booking
    monkeypatch.setattr(tb.store, "update_booking", boom)
    assert run_due(tb, NOW) == [f"reminder:{b.id}"]
    assert len(tb.mail.sent) == 1
    assert stored_booking(tb).reminder_sent is False          # the flag write failed
    assert any(r.decision == "job_reminder_sent" for r in tb.store.audit_rows(f"job:reminder:{b.id}"))

    # exec-p2: the replay finds the outbox row done, returns acted, heals the flag and sends nothing more
    monkeypatch.setattr(tb.store, "update_booking", real)
    assert run_due(tb, NOW) == [f"reminder:{b.id}"]
    assert len(tb.mail.sent) == 1
    assert stored_booking(tb).reminder_sent is True
    assert run_due(tb, NOW) == [] and len(tb.mail.sent) == 1


def test_followup_counter_write_failure_still_sends_once_and_dedupes(monkeypatch):
    tb, t = thread_tb()

    def boom(thread):
        raise RuntimeError("db write failed")

    real = tb.store.upsert_thread
    monkeypatch.setattr(tb.store, "upsert_thread", boom)
    assert run_due(tb, NOW) == [f"followup:thread:{t.id}"]
    assert len(tb.mail.sent) == 1
    assert tb.store.get_thread("g-reg").follow_ups_sent == 0   # the counter write failed
    assert any(r.decision == "job_followup_sent" for r in tb.store.audit_rows(f"job:followup:thread:{t.id}"))

    # exec-p2: the replay returns acted, heals the counter and sends nothing more
    monkeypatch.setattr(tb.store, "upsert_thread", real)
    assert run_due(tb, NOW) == [f"followup:thread:{t.id}"]
    assert len(tb.mail.sent) == 1
    assert tb.store.get_thread("g-reg").follow_ups_sent == 1
    assert run_due(tb, NOW) == [] and len(tb.mail.sent) == 1


def test_second_followup_at_exactly_one_period_is_still_allowed():
    tb, t = thread_tb()
    assert run_due(tb, NOW) == [f"followup:thread:{t.id}"]
    tb.clock.set_now(NOW + timedelta(days=3))                   # exactly one full after_days period
    assert run_due(tb) == [f"followup:thread:{t.id}"]
    assert len(tb.mail.sent) == 2
    assert tb.store.get_thread("g-reg").follow_ups_sent == 2
