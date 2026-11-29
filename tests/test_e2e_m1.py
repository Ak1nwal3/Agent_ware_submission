import json

from fakes import NOW, assert_no_canary_or_forbidden, booking_script, mail_message, make_toolbox

from backoffice.scheduler.poll import poll_once


def test_poll_booking_end_to_end_and_idempotent():
    tb = make_toolbox(booking_script())
    tb.mail.inbox.append(mail_message())
    tb.mail.sticky = True  # mailbox keeps returning the mail: idempotency must come from the audit log
    assert poll_once(tb) == 1
    assert len(tb.tool_calls("calendar.create_event")) == 1
    sends = tb.tool_calls("gmail.send")
    assert len(sends) == 1 and sends[0][1]["to"] == "ada@example.org"
    assert tb.config.ai_disclosure in sends[0][1]["body"] and "NGN 5,000" in sends[0][1]["body"]
    assert {c[1]["label"] for c in tb.tool_calls("gmail.add_label")} == {"backoffice/booking"}
    assert "m1" in tb.mail.read
    assert len(tb.store.bookings_between(NOW, NOW.replace(year=2027))) == 1
    steps = [r.decision for r in tb.store.audit_rows("m1")]
    assert steps[0] == "input_received" and steps[-1].startswith("outcome:acted")
    assert poll_once(tb) == 0
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.tool_calls("gmail.send")) == 1
    assert_no_canary_or_forbidden(tb.calls)


def test_poll_while_paused_then_resume_processes():
    tb = make_toolbox(booking_script())
    tb.mail.inbox.append(mail_message())
    tb.mail.sticky = True
    tb.store.set_paused(True)
    poll_once(tb)
    assert tb.mail.sent == [] and tb.cal.events == {}
    tb.store.set_paused(False)
    assert poll_once(tb) == 1 and len(tb.mail.sent) == 1


def test_poll_isolates_failing_message(monkeypatch):
    import backoffice.core.pipeline as P
    real = P.process_input
    monkeypatch.setattr(P, "process_input", lambda it, t: (_ for _ in ()).throw(RuntimeError("x")) if it.id == "bad" else real(it, t))
    tb = make_toolbox(booking_script())
    tb.mail.inbox += [mail_message("bad"), mail_message("good")]
    assert poll_once(tb) == 1 and len(tb.mail.sent) == 1


def test_trace_writer(tmp_path):
    from traces.writer import dump_trace
    tb = make_toolbox(booking_script())
    tb.mail.inbox.append(mail_message())
    poll_once(tb)
    out = dump_trace(tb.store, str(tmp_path / "m1-test.jsonl"))
    rows = [json.loads(line) for line in open(out, encoding="utf-8")]
    assert rows and rows[0]["input_id"] == "m1"
