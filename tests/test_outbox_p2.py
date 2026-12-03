"""exec-p2 acceptance tests (docs/plans/exec-p2.md). Written against the contract, before core/integrations land.

WAITS maps each test to the build wave it needs. Until that wave ships the test FAILS clearly (never skipped):
  runtime      = store/ (SqliteStore outbox)           wave 1
  core         = core/ executor steps, claims, guards  wave 2
  integrations = channels/ deliver_queue claims        wave 3
Tests not listed run on contracts + tests/fakes.py only and must pass now."""
from __future__ import annotations

from fakes import as_web_owner

import re
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from fakes import (NOW, authorised_ctx, TZ, Crash, FakeOutboxStore, booking_item, make_toolbox, make_twilio_toolbox, seed_booking,
                   seed_client, seed_quote, seed_thread)
from pydantic import ValidationError
from test_google_link import w  # noqa: F401  (fixture)

from backoffice.contracts.actions import (POLICY, Action, ActionOutcome, BookArgs, CancelArgs, ConfigChangeArgs,
                                          DocsAppendArgs, EmailCustomersBatchArgs, OwnerNotifyArgs,
                                          RescheduleArgs, SendReplyArgs, SetPauseArgs, SheetsRowArgs)
from backoffice.contracts.db import OutboxEntry, OutboxStep, OwnerQueuedMessage
from backoffice.core import executor as X
from backoffice.store.sqlite import SqliteStore

SRC = Path(__file__).resolve().parents[1] / "src" / "backoffice"
ADA, BOLA = "ada@example.org", "bola@example.org"
CANARY = "sk-test-CANARYCANARYCANARY123456"

WAITS = {
    "test_sqlite_claim_table": "runtime", "test_sqlite_concurrent_claim_one_winner": "runtime",
    "test_sqlite_table_added_to_existing_db": "runtime", "test_sqlite_redacts_result_and_steps": "runtime",
    "test_sqlite_get_booking": "runtime",
    "test_key_stable_under_body_and_slot_drift": "core", "test_key_differs_by_identity": "core",
    "test_scheduler_key_ignores_body": "core", "test_replay_returns_stored_result_no_tool_call": "core",
    "test_no_input_id_refused": "core", "test_poll_once_twice_one_effect": "core",
    "test_crash_after_create_event_resumes_once": "core", "test_crash_after_send_confirmation_stores_booking": "core",
    "test_crash_reschedule_after_move": "core", "test_crash_cancel_after_cancel_event": "core",
    "test_crash_config_after_save_config": "core", "test_running_send_is_not_resent_one_alert": "core",
    "test_crashed_idempotent_step_is_rerun": "core", "test_resume_blocked_while_paused_then_completes": "core",
    "test_guard_replayed_report_message": "core", "test_guard_replayed_yes_does_not_approve_next": "core",
    "test_guard_replayed_batch_message": "core", "test_guard_replayed_onboarding_message_one_draft": "core",
    "test_guard_reminder_mark_sent_failed": "core", "test_guard_followup_counter_swallowed": "core",
    "test_guard_reminder_stale_write_reread_kept": "core", "test_guard_batch_paused_then_resume_rest_only": "core",
    "test_guard_batch_crash_resumes_at_recipient_3": "core", "test_nit2_per_recipient_check_and_rows": "core",
    "test_nit2_single_caller_check_ignored_for_many": "core", "test_nit4_paused_prechecks": "core",
    "test_nit4_rate_limited_prechecks": "core", "test_nit5_owner_notify_audited": "core",
    "test_nit5_ctxless_owner_sends_audited": "core", "test_fail_closed_outbox_unavailable": "core",
    "test_no_extra_argument_in_src": "core", "test_resume_cancel_uses_store_only": "core",
    "test_deliver_queue_concurrent_and_crash_at_most_once": "integrations",
}


# ============================ helpers ============================
def mk(script=None, **kw):
    return make_toolbox(script, store=FakeOutboxStore(":memory:"), **kw)


def disc(tb):
    return tb.config.ai_disclosure


def reply(tb, to=ADA, rt="clarify", input_id="m1", body=None, origin="email"):
    body = body if body is not None else f"Hello, thanks for writing.\n{disc(tb)}"
    return Action(kind="send_reply", origin=origin, input_id=input_id,
                  args=SendReplyArgs(reply_type=rt, to=to, subject="Re", body=body))


def note(tb, text="hello", input_id="o1", purpose="alert"):
    return Action(kind="owner_notify", origin="owner", input_id=input_id,
                  args=OwnerNotifyArgs(purpose=purpose, text=text))


def book(tb, input_id="m1", cid=None, start_h=24, body=None):
    cid = cid if cid is not None else seed_client(tb.store, ADA)
    s = NOW + timedelta(hours=start_h)
    return Action(kind="book", origin="email", input_id=input_id, args=BookArgs(
        service="Haircut", start=s, end=s + timedelta(minutes=45), client_name="Ada", subject="Booked",
        body=body or f"Booked.\n{disc(tb)}", to=ADA, thread_id="t1", client_id=cid))


def run(tb, a, **kw):
    item = booking_item(id=a.input_id or "x", sender=ADA)
    return X.execute(a, tb, ctx=authorised_ctx(tb, a, item), **kw)


LEASE = timedelta(minutes=10)


def resume_as_new_process(monkeypatch, tb=None):
    """A new runner id, and (with tb) the clock past the 10 min lease so the dead runner's row may be taken over."""
    monkeypatch.setattr(X, "_RUNNER", "process-2", raising=False)
    if tb is not None:
        tb.clock.set_now(tb.clock.now() + LEASE + timedelta(minutes=1))


def alerts(tb):
    return tb.owner_fake.alerts


def stuck_rows(tb):
    return [r for r in tb.store.audit_rows() if r.decision == "outbox_stuck"]


def crash_in_send(tb):
    """gmail.send raises Crash (the process dies inside the send); any later send is recorded in mail.sent."""
    real, n = tb.mail.send, {"n": 0}

    def s(*a, **k):
        n["n"] += 1
        if n["n"] == 1:
            raise Crash("died in send")
        return real(*a, **k)
    tb.mail.send = s


def seed_booking_with_event(tb, hours=48):
    from backoffice.contracts.tools import CalendarEvent
    cid = seed_client(tb.store, ADA)
    b = seed_booking(tb.store, cid, start=NOW + timedelta(hours=hours))
    b.calendar_event_id = tb.cal.create_event(CalendarEvent(title="Haircut", start=b.start, end=b.end))
    tb.store.update_booking(b)
    tb.calls.clear()
    return b


def resched(tb, b, input_id="m2"):
    s = b.start + timedelta(hours=2)
    return Action(kind="reschedule", origin="email", input_id=input_id, args=RescheduleArgs(
        booking_id=b.id, start=s, end=s + timedelta(minutes=45), subject="Moved",
        body=f"Moved.\n{disc(tb)}", to=ADA, thread_id="t1"))


def cancel(tb, b, input_id="m3"):
    return Action(kind="cancel", origin="email", input_id=input_id, args=CancelArgs(
        booking_id=b.id, subject="Cancelled", body=f"Cancelled.\n{disc(tb)}", to=ADA, thread_id="t1"))


def entry(key="k1", **kw):
    return OutboxEntry(key=key, kind="send_reply", origin="email", input_id="m1", created_at=NOW, updated_at=NOW, **kw)


# ============================ 1. contracts (pass now) ============================
def test_contracts_import_and_validate():
    OutboxStep(name="create_event", state="done", value="ev1", at=NOW)
    for name in ("outbox_claim", "outbox_save", "outbox_get", "outbox_list", "get_booking"):
        assert hasattr(FakeOutboxStore, name) and name in __import__(
            "backoffice.contracts.db", fromlist=["Store"]).Store.__dict__
    with pytest.raises(ValidationError):
        ConfigChangeArgs(op="apply")
    with pytest.raises(ValidationError):
        ConfigChangeArgs(op="undo")
    ConfigChangeArgs(op="apply", draft_id=1)
    ConfigChangeArgs(op="undo", version_id=2)
    s = NOW
    BookArgs(service="H", start=s, end=s, subject="s", body="b")  # old constructors still work
    RescheduleArgs(booking_id=1, start=s, end=s, subject="s", body="b")
    CancelArgs(booking_id=1, subject="s", body="b")
    assert ActionOutcome(status="done").key == "" and ActionOutcome(status="done").replayed is False
    assert POLICY["set_pause"].outbox is False and POLICY["mailbox"].outbox is False
    assert POLICY["book"].outbox is True


# ============================ 2. store ============================
def _claim_table(st):
    r, ok = st.outbox_claim(entry(action_json='{"a":1}'), "p1")
    assert ok and r.status == "running" and r.attempts == 1 and r.runner == "p1"
    r2, ok = st.outbox_claim(entry(action_json='{"a":2}'), "p1")  # same runner, live
    assert not ok and r2.status == "running" and r2.action_json == '{"a":1}'
    fresh, ok = st.outbox_claim(entry(), "p2")  # N1: p1's row is within the 10 min lease: refused
    assert not ok and fresh.runner == "p1" and fresh.attempts == 1
    almost = entry().model_copy(update={"updated_at": NOW + LEASE - timedelta(seconds=1)})
    assert not st.outbox_claim(almost, "p2")[1]
    stale = entry().model_copy(update={"updated_at": NOW + LEASE})  # exactly 10 min: takeover
    r3, ok = st.outbox_claim(stale, "p2")  # first writer's action wins
    assert ok and r3.attempts == 2 and r3.runner == "p2" and r3.action_json == '{"a":1}'
    r3.status, r3.steps = "done", [OutboxStep(name="s", state="done", value=1, at=NOW)]
    st.outbox_save(r3)
    r4, ok = st.outbox_claim(entry(), "p3")
    assert not ok and r4.status == "done" and r4.steps[0].name == "s"
    for i, status in enumerate(("failed", "pending", "queued")):
        e = entry(f"x{i}", status=status)
        st.outbox_claim(entry(f"x{i}"), "p1")  # insert
        row = st.outbox_get(f"x{i}")
        row.status = status
        st.outbox_save(row)
        row, ok = st.outbox_claim(entry(f"x{i}"), "p1")  # even the same runner may re-claim a non-running row
        assert ok and row.status == "running", status
    assert st.outbox_get("nope") is None
    with pytest.raises(KeyError):
        st.outbox_save(entry("missing"))
    assert [e.key for e in st.outbox_list()][0] == "k1"  # newest first: the takeover refreshed updated_at to NOW+LEASE
    assert {e.key for e in st.outbox_list("!done")} == {"x0", "x1", "x2"}  # "!done" = every unfinished row
    assert all(e.status == "done" for e in st.outbox_list("done"))


def test_fake_claim_table():
    _claim_table(FakeOutboxStore(":memory:"))


def test_sqlite_claim_table():
    _claim_table(SqliteStore(":memory:"))


def _race(st):
    wins, barrier = [], threading.Barrier(8)

    def go(i):
        barrier.wait()
        wins.append(st.outbox_claim(entry("race"), "one-process")[1])
    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert wins.count(True) == 1 and len(wins) == 8


def test_fake_concurrent_claim_one_winner():
    _race(FakeOutboxStore(":memory:"))


def test_sqlite_concurrent_claim_one_winner(tmp_path):
    _race(SqliteStore(str(tmp_path / "race.db")))


def test_sqlite_concurrent_claim_two_connections(tmp_path):
    """Atomic across two SqliteStore objects on one file (two processes), not just one lock."""
    p = str(tmp_path / "two.db")
    a, b = SqliteStore(p), SqliteStore(p)
    r = [a.outbox_claim(entry("k"), "A")[1], b.outbox_claim(entry("k"), "A")[1]]
    assert r.count(True) == 1  # same runner id, second connection sees the row as live


def test_sqlite_table_added_to_existing_db(tmp_path):
    p = tmp_path / "old.db"
    old = SqliteStore(str(p))
    old.kv_set("keep", "me")
    del old
    with sqlite3.connect(p) as c:  # a pre-P2 file has no outbox table
        c.execute("DROP TABLE IF EXISTS outbox")
    new = SqliteStore(str(p))
    assert new.kv_get("keep") == "me" and new.outbox_list() == []
    new.outbox_claim(entry(), "p1")
    assert SqliteStore(str(p)).outbox_get("k1") is not None  # persisted


def test_sqlite_redacts_result_and_steps(tmp_path):
    p = tmp_path / "r.db"
    st = SqliteStore(str(p))
    st.outbox_claim(entry(), "p1")
    e = st.outbox_get("k1")
    e.result = {"note": f"token {CANARY}"}
    e.steps = [OutboxStep(name="s", state="done", value=f"key {CANARY}", at=NOW)]
    st.outbox_save(e)
    with sqlite3.connect(p) as c:
        blob = " ".join(str(v) for row in c.execute("SELECT * FROM outbox") for v in row)
    assert CANARY not in blob


def test_sqlite_get_booking():
    st = SqliteStore(":memory:")
    b = seed_booking(st, seed_client(st))
    assert st.get_booking(b.id).id == b.id and st.get_booking(9999) is None


# ============================ 3. key ============================
def test_key_stable_under_body_and_slot_drift():
    tb = mk()
    cid = seed_client(tb.store, ADA)
    o1 = run(tb, book(tb, cid=cid, start_h=24, body=f"Booked A.\n{disc(tb)}"))
    o2 = run(tb, book(tb, cid=cid, start_h=30, body=f"Booked B, different words.\n{disc(tb)}"))  # LLM drift
    assert o1.key and o1.key == o2.key and o2.replayed and len(tb.tool_calls("calendar.create_event")) == 1
    a, b = reply(tb, body=f"One.\n{disc(tb)}"), reply(tb, body=f"Two.\n{disc(tb)}")
    assert run(tb, a).key == run(tb, b).key


def test_key_differs_by_identity():
    tb = mk()
    k = lambda a: run(tb, a).key  # noqa: E731
    keys = {k(reply(tb, to=ADA)), k(reply(tb, to=BOLA)), k(reply(tb, rt="offer")), k(reply(tb, input_id="m9")),
            k(note(tb, "a", purpose="alert")), k(note(tb, "b", purpose="alert"))}
    assert len(keys) == 6 and "" not in keys
    b1, b2 = seed_booking_with_event(tb, 48), seed_booking_with_event(tb, 72)
    assert k(cancel(tb, b1, "same")) != k(cancel(tb, b2, "same"))


def test_scheduler_key_ignores_body():
    tb = mk()
    a = reply(tb, rt="reminder", input_id="job:reminder:7:2026-12-01", origin="scheduler", body=f"A\n{disc(tb)}")
    b = reply(tb, rt="reminder", input_id="job:reminder:7:2026-12-01", origin="scheduler", body=f"B\n{disc(tb)}")
    c = reply(tb, rt="reminder", input_id="job:reminder:7:2026-12-02", origin="scheduler")
    assert run(tb, a).key == run(tb, b).key != run(tb, c).key


def test_no_input_id_refused():
    tb = mk()
    o = run(tb, reply(tb, input_id=""))
    assert o.status == "refused" and "no input_id" in o.reasons[0] and tb.mail.sent == []


# ============================ 4. replay ============================
def test_replay_returns_stored_result_no_tool_call():
    tb = mk()
    for a in (reply(tb), book(tb), note(tb)):
        first = run(tb, a)
        assert first.status == "done" and not first.replayed
        n = len(tb.calls)
        second = run(tb, a)
        assert second.replayed and second.status == "done" and second.key == first.key
        assert set(second.result) == set(first.result) and len(tb.calls) == n, a.kind
        assert any(r.decision == f"execute:{a.kind}:replayed" for r in tb.store.audit_rows(a.input_id))


def test_poll_once_twice_one_effect():
    from fakes import booking_script, mail_message
    from backoffice.scheduler.poll import poll_once
    tb = mk(booking_script())
    tb.mail.inbox.append(mail_message())
    tb.mail.sticky = True
    poll_once(tb)
    poll_once(tb)
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.mail.sent) == 1
    assert len(tb.store.bookings_between(NOW, NOW.replace(year=2027))) == 1
    assert tb.store.outbox_list(), "the book action must be an outbox row"


# ============================ 6/7/8/9. crash and resume ============================
def _baseline_book_calls():
    tb = mk()
    run(tb, book(tb))
    return tb


def _assert_book_once(tb, base):
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.mail.sent) == 1
    assert len(tb.store.bookings_between(NOW, NOW.replace(year=2027))) == 1
    assert len(tb.tool_calls("sheets.append_row")) == len(base.tool_calls("sheets.append_row"))
    assert len(tb.tool_calls("sheets.update_cell")) == len(base.tool_calls("sheets.update_cell"))


def test_crash_after_create_event_resumes_once(monkeypatch):
    base, tb = _baseline_book_calls(), mk()
    a = book(tb)
    tb.store.crash_at = ("send_confirmation", "running")  # create_event is done, the process dies
    with pytest.raises(Crash):
        run(tb, a)
    assert len(tb.tool_calls("calendar.create_event")) == 1 and tb.mail.sent == []
    resume_as_new_process(monkeypatch, tb)
    o = run(tb, a)
    assert o.status == "done"
    _assert_book_once(tb, base)
    assert any(r.decision == "outbox_resume" for r in tb.store.audit_rows())


def test_crash_after_send_confirmation_stores_booking(monkeypatch):
    base, tb = _baseline_book_calls(), mk()
    a = book(tb)
    tb.store.crash_at = ("store_booking", "running")  # email sent and recorded done, booking not stored
    with pytest.raises(Crash):
        run(tb, a)
    assert len(tb.mail.sent) == 1 and tb.store.bookings_between(NOW, NOW.replace(year=2027)) == []
    resume_as_new_process(monkeypatch, tb)
    assert run(tb, a).status == "done"
    _assert_book_once(tb, base)


def test_crash_reschedule_after_move(monkeypatch):
    tb = mk()
    b = seed_booking_with_event(tb)
    a = resched(tb, b)
    tb.store.crash_at = ("store_update", "running")
    with pytest.raises(Crash):
        run(tb, a)
    assert len(tb.tool_calls("calendar.move_event")) == 1
    resume_as_new_process(monkeypatch, tb)
    assert run(tb, a).status == "done"
    assert len(tb.tool_calls("calendar.move_event")) == 1 and len(tb.mail.sent) == 1
    assert tb.store.get_booking(b.id).start == a.args.start


def test_crash_cancel_after_cancel_event(monkeypatch):
    tb = mk()
    b = seed_booking_with_event(tb)
    a = cancel(tb, b)
    tb.store.crash_at = ("store_cancelled", "running")
    with pytest.raises(Crash):
        run(tb, a)
    resume_as_new_process(monkeypatch, tb)
    assert run(tb, a).status == "done"
    assert len(tb.tool_calls("calendar.cancel_event")) == 1 and len(tb.mail.sent) == 1
    assert tb.store.get_booking(b.id).status == "cancelled"


@as_web_owner
def test_crash_config_after_save_config(monkeypatch):
    from backoffice.contracts.config import ConfigExtraction, ServiceDraft
    from backoffice.contracts.tools import OwnerInbound
    from backoffice.onboarding import handle_owner_message, pending_draft
    ext = ConfigExtraction(services=[ServiceDraft(name="Braids", price=16000, duration_min=120, confidence=0.95)])
    tb = mk({ConfigExtraction: ext})
    handle_owner_message(OwnerInbound(message_id="w1", from_number=tb.config.trust.owner_whatsapp,
                                      body="Braids 16,000 for 2 hours", media=[], received_at=NOW), tb)
    ap = pending_draft(tb.store)
    a = Action(kind="config_change", origin="onboarding", input_id=f"approval:{ap.id}",
               args=ConfigChangeArgs(op="apply", draft_id=ap.id))
    tb.store.crash_at = ("add_version", "running")  # config saved, version row not yet written
    with pytest.raises(Crash):
        X.execute(a, tb)
    resume_as_new_process(monkeypatch, tb)
    assert X.execute(a, tb).status == "done"
    vs = tb.store.list_config_versions()
    assert len(vs) == 1 and tb.store.get_approval(ap.id).decision == "approved"
    assert vs[0].before != vs[0].after and any(s["name"] == "Braids" and s["price"] == 16000 for s in vs[0].after["services"])
    assert not any(s["name"] == "Braids" and s["price"] == 16000 for s in vs[0].before["services"])  # before-snapshot survived the crash
    assert any(s.name == "snapshot_before" and s.state == "done" for s in tb.store.outbox_list()[0].steps)


@pytest.mark.parametrize("mk_action", [lambda tb: book(tb), lambda tb: reply(tb)])
def test_running_send_is_not_resent_one_alert(monkeypatch, mk_action):
    tb = mk()
    a = mk_action(tb)
    crash_in_send(tb)
    with pytest.raises(Crash):
        run(tb, a)
    resume_as_new_process(monkeypatch, tb)
    o = run(tb, a)
    assert o.status == "failed" and tb.mail.sent == []  # never blindly resent
    row = tb.store.outbox_list()[0]
    assert row.status == "failed" and row.result.get("stuck")
    assert len(stuck_rows(tb)) == 1 and len(alerts(tb)) == 1
    resume_as_new_process(monkeypatch, tb)
    monkeypatch.setattr(X, "_RUNNER", "process-3")
    run(tb, a)
    assert tb.mail.sent == [] and len(alerts(tb)) == 1 and len(stuck_rows(tb)) == 1  # third attempt: no new alert


def test_crashed_idempotent_step_is_rerun(monkeypatch):
    tb = mk()
    b = seed_booking_with_event(tb)
    a = resched(tb, b)
    real, n = tb.cal.move_event, {"n": 0}

    def move(*x, **k):
        n["n"] += 1
        if n["n"] == 1:
            raise Crash("died in move_event")
        return real(*x, **k)
    tb.cal.move_event = move
    with pytest.raises(Crash):
        run(tb, a)
    resume_as_new_process(monkeypatch, tb)
    assert run(tb, a).status == "done" and n["n"] == 2 and len(tb.mail.sent) == 1
    assert alerts(tb) == [] and stuck_rows(tb) == []
    assert tb.store.outbox_list()[0].attempts == 2, "resumed through the outbox, not a fresh run"


def test_resume_blocked_while_paused_then_completes(monkeypatch):
    tb = mk()
    a = book(tb)
    tb.store.crash_at = ("send_confirmation", "running")
    with pytest.raises(Crash):
        run(tb, a)
    tb.store.set_paused(True)
    resume_as_new_process(monkeypatch, tb)
    o = run(tb, a)
    assert o.status == "refused" and tb.mail.sent == [] and len(tb.tool_calls("calendar.create_event")) == 1
    row = tb.store.outbox_list()[0]
    assert row.status == "pending" and not row.result.get("stuck") and stuck_rows(tb) == []
    assert row.attempts == 1, "a pre-check refusal does not raise attempts"
    tb.store.set_paused(False)
    assert run(tb, a).status == "done"
    assert len(tb.mail.sent) == 1 and len(tb.tool_calls("calendar.create_event")) == 1


# ============================ 10. removed guards: scenario still covered ============================
def _claim_rows(tb):
    return [e for e in tb.store.outbox_list() if e.action_json == ""]


def test_guard_replayed_report_message():
    from test_m2d_owner_tasks import say
    tb = mk()
    first = say(tb, "report", mid="SM-R1")
    rows, n = len(tb.tool_calls("sheets.append_row")), len(tb.calls)
    again = say(tb, "report", mid="SM-R1")
    assert again == [] and len(tb.calls) == n and len(tb.tool_calls("sheets.append_row")) == rows and first
    assert _claim_rows(tb), "the replay must be stopped by the message claim"


def test_guard_replayed_yes_does_not_approve_next():
    from test_m2d_owner_tasks import dec, say, three
    tb = mk()
    a1, a2, a3 = three(tb)
    say(tb, "pending", mid="SM-1")
    say(tb, "yes", mid="SM-2")
    say(tb, "yes", mid="SM-2")  # Twilio retry of the same message
    assert dec(tb, a1) == "approved" and dec(tb, a2) == dec(tb, a3) == "pending"
    assert _claim_rows(tb)


def test_guard_replayed_batch_message():
    from test_m2d_owner_tasks import mail_tb, preview, say
    tb = mail_tb(store=FakeOutboxStore(":memory:"))
    _, pend = preview(tb)
    say(tb, f"{pend[0].id} 1", mid="SM-B1")
    sent = len(tb.mail.sent)
    say(tb, f"{pend[0].id} 1", mid="SM-B1")
    assert sent == 2 and len(tb.mail.sent) == sent and _claim_rows(tb)


def test_guard_replayed_onboarding_message_one_draft():
    from backoffice.contracts.config import ConfigExtraction, ServiceDraft
    from backoffice.contracts.tools import OwnerInbound
    from fakes import owner_cmd as handle_owner_message
    ext = ConfigExtraction(services=[ServiceDraft(name="Braids", price=16000, duration_min=120, confidence=0.95)])
    from backoffice.contracts.llm_steps import OwnerIntent
    tb = mk({ConfigExtraction: ext, OwnerIntent: OwnerIntent(kind="setup_change", confidence=0.9)})
    m = OwnerInbound(message_id="SM-O1", from_number=tb.config.trust.owner_whatsapp,
                     body="Braids 16,000 for 2 hours", media=[], received_at=NOW)
    handle_owner_message(m, tb)
    handle_owner_message(m, tb)
    assert len([a for a in tb.store.list_approvals() if a.kind == "config_draft"]) == 1 and _claim_rows(tb)


def test_guard_reminder_mark_sent_failed(monkeypatch):
    from backoffice.core import proactive as P
    tb = mk()
    b = seed_booking_with_event(tb, 12)
    stale = b.model_copy()  # what the next tick would read again
    real = P._set_reminder_sent
    monkeypatch.setattr(P, "_set_reminder_sent", lambda *a: (_ for _ in ()).throw(RuntimeError("write failed")))
    P.send_appointment_reminder(tb, b)
    assert len(tb.mail.sent) == 1
    monkeypatch.setattr(P, "_set_reminder_sent", real)
    tb.clock.set_now(NOW + timedelta(minutes=5))
    P.send_appointment_reminder(tb, stale)
    assert len(tb.mail.sent) == 1, "replay must not resend"
    assert tb.store.get_booking(b.id).reminder_sent is True, "flag healed from the replay"


def test_guard_followup_counter_swallowed(monkeypatch):
    from backoffice.core import proactive as P
    tb = mk()
    cid = seed_client(tb.store, ADA)
    th = seed_thread(tb.store, "t-1", cid, last_activity=NOW - timedelta(days=5))
    real_up = tb.store.upsert_thread
    monkeypatch.setattr(P, "_mark_chase", lambda *a: None)
    monkeypatch.setattr(tb.store, "upsert_thread", lambda t: (_ for _ in ()).throw(RuntimeError("write failed")))
    P.send_followup(tb, th.model_copy())
    assert len(tb.mail.sent) == 1
    monkeypatch.setattr(tb.store, "upsert_thread", real_up)
    tb.clock.set_now(NOW + timedelta(days=4))
    P.send_followup(tb, th.model_copy())  # counter still 0 -> same n=1 -> same key
    assert len(tb.mail.sent) == 1


def test_guard_reminder_stale_write_reread_kept():
    from backoffice.core import proactive as P
    tb = mk()
    b = seed_booking_with_event(tb, 12)
    stale = b.model_copy()
    b.status = "cancelled"
    tb.store.update_booking(b)  # cancelled meanwhile
    P._set_reminder_sent(tb, stale)
    now = tb.store.get_booking(b.id)
    assert now.status == "cancelled" and now.reminder_sent is False


def _batch_tb(n=4):
    from test_m2d_owner_tasks import mail_tb, preview
    emails = [f"c{i}@example.org" for i in range(n)]
    tb = mail_tb(emails, store=FakeOutboxStore(":memory:"))
    return tb, preview(tb)[1][0]


def test_guard_batch_paused_then_resume_rest_only():
    from test_m2d_owner_tasks import say
    tb, ap = _batch_tb(3)
    real, n = tb.mail.send, {"n": 0}

    def pause_after_one(*a, **k):
        r = real(*a, **k)
        tb.store.set_paused(True)
        return r
    tb.mail.send = pause_after_one
    say(tb, f"{ap.id} 1")
    assert len(tb.mail.sent) == 1 and tb.store.get_approval(ap.id).decision == "approved"  # B2: partial stop
    assert not tb.store.get_approval(ap.id).executed_hash
    tb.mail.send = real
    tb.store.set_paused(False)
    say(tb, f"{ap.id} 1")
    assert sorted(m["to"] for m in tb.mail.sent) == [f"c{i}@example.org" for i in range(3)]
    assert len(tb.mail.sent) == 3
    assert len([a for a in tb.store.list_approvals() if a.kind == "owner_task"]) == 1, "no second approval row"


def test_guard_batch_paused_before_any_send_stays_pending():
    from test_m2d_owner_tasks import say
    tb, ap = _batch_tb(3)
    tb.store.set_paused(True)
    say(tb, f"{ap.id} 1")
    got = tb.store.get_approval(ap.id)
    assert tb.mail.sent == [] and got.decision == "pending" and got.executed_hash == ""
    tb.store.set_paused(False)
    say(tb, f"{ap.id} 1")
    assert len(tb.mail.sent) == 3


@as_web_owner
def test_guard_batch_crash_resumes_at_recipient_3(monkeypatch):
    tb, ap = _batch_tb(4)
    real, n = tb.mail.send, {"n": 0}

    def die_third(*a, **k):
        n["n"] += 1
        if n["n"] == 3:
            raise Crash("died before recipient 3 went out")
        return real(*a, **k)
    tb.mail.send = die_third
    from backoffice.core import owner_mail
    with pytest.raises(Crash):
        owner_mail.execute(ap, tb)
    assert len(tb.mail.sent) == 2
    tb.mail.send = real
    resume_as_new_process(monkeypatch, tb)
    owner_mail.execute(ap, tb)
    to = [m["to"] for m in tb.mail.sent]
    # recipient 3 was `running` + external: stuck, never blindly resent; 1,2 never repeated; 4 may follow or wait
    assert to.count("c0@example.org") == to.count("c1@example.org") == 1 and "c2@example.org" not in to


# ============================ 11. NIT 2 ============================
def _batch(tb, rcpts, body=None):
    return Action(kind="email_customers_batch", origin="owner", input_id="approval:7", args=EmailCustomersBatchArgs(
        recipients=rcpts, subject="Hi", body=body or f"News.\n{disc(tb)}"))


@as_web_owner
def test_nit2_per_recipient_check_and_rows():
    from backoffice.contracts.llm_steps import SelfCheckResult
    tb = mk()
    r = ["a@example.org", "b@example.org", "c@example.org"]
    real = X.run_self_check
    seen = []

    def fake_check(item, tools, *, to, body, **kw):
        seen.append(to)
        # a really failing check: a stray price in the body is not on the price list
        return real(item, tools, to=to, body=body + (" Pay NGN 99." if to == r[1] else ""), **kw)
    X.run_self_check = fake_check
    try:
        o = X.execute(_batch(tb, r), tb, item=booking_item(id="approval:7", sender="owner"))
    finally:
        X.run_self_check = real
    assert [m["to"] for m in tb.mail.sent] == [r[0]] and seen[:2] == r[:2]
    assert o.result["sent"] == [r[0]] and o.result["remaining"] == r[2:] or o.result.get("remaining")
    assert r[1] in " ".join(o.reasons) + str(o.result.get("stop"))
    rows = [e for e in tb.store.outbox_list() if e.kind == "email_customers_batch"]
    assert len(rows) >= 2 and len({e.key for e in rows}) == len(rows)
    assert isinstance(SelfCheckResult(), SelfCheckResult)


@as_web_owner
def test_nit2_single_caller_check_ignored_for_many():
    """exec-p3: no caller-supplied check exists; the executor checks the batch itself (N recipients, N sends)."""
    tb = mk()
    r = ["a@example.org", "b@example.org"]
    X.execute(_batch(tb, r), tb, item=booking_item(id="approval:7", sender="owner"))
    assert len(tb.mail.sent) == 2
    tb1 = mk()
    X.execute(_batch(tb1, r[:1]), tb1, item=booking_item(id="approval:7", sender="owner"))
    assert len(tb1.mail.sent) == 1
    with pytest.raises(TypeError):
        X.execute(_batch(tb1, r), tb1, check=None)  # the parameter is gone


# ============================ 12. NIT 4 ============================
def _no_effect(tb, o, reason):
    assert o.status == "refused" and reason in " ".join(o.reasons)
    assert tb.tool_calls("calendar.create_event") == [] and tb.tool_calls("calendar.cancel_event") == []
    assert tb.tool_calls("calendar.move_event") == [] and tb.mail.sent == [] and alerts(tb) == []


def _kinds(tb):
    b = seed_booking_with_event(tb)
    return [book(tb), resched(tb, b), cancel(tb, b)]


def test_nit4_paused_prechecks():
    tb = mk()
    acts = _kinds(tb)
    tb.store.set_paused(True)
    llm_calls = len(tb.fake_llm.seen)
    for a in acts:
        _no_effect(tb, run(tb, a), "paused")
    assert len(tb.fake_llm.seen) == llm_calls, "tone LLM must not run while paused"


def test_nit4_rate_limited_prechecks():
    cfg = __import__("fakes").load_cfg().model_copy(update={"email_rate_limit_per_hour": 3})
    tb = mk(cfg=cfg)
    acts = _kinds(tb)
    for _ in range(3):
        tb.store.record_email_sent(NOW)  # the hourly budget is used up
    for a in acts:
        _no_effect(tb, run(tb, a), "rate_limited")
    assert tb.store.get_booking(acts[2].args.booking_id).status == "confirmed"
    tb.clock.set_now(NOW + timedelta(hours=2))  # the limit clears: same keys now run, once
    for a in acts:
        assert run(tb, a).status == "done"
    assert len(tb.tool_calls("calendar.create_event")) == 1 and len(tb.tool_calls("calendar.cancel_event")) == 1


# ============================ 13. NIT 5 ============================
def test_nit5_owner_notify_audited():
    tb = mk()
    run(tb, note(tb, "secret-looking text 12345", input_id="o9", purpose="report"))
    rows = [r for r in tb.store.audit_rows() if r.decision == "execute:owner_notify:done"]
    assert len(rows) == 1 and "purpose=report" in (rows[0].input + rows[0].reason + rows[0].result)
    assert "secret-looking text" not in " ".join(f"{r.input}{r.decision}{r.result}{r.reason}" for r in rows)


def test_nit5_ctxless_owner_sends_audited():
    from backoffice.core import owner_commands, owner_focus, owner_intent  # noqa: F401
    from test_m2d_owner_tasks import say
    tb = mk()
    say(tb, "help", mid="SM-H1")  # owner_commands._say path
    assert any(r.decision.startswith("execute:owner_notify") for r in tb.store.audit_rows())
    for r in tb.store.audit_rows():
        if r.decision.startswith("execute:owner_notify"):
            assert tb.owner_fake.alerts[0] not in r.input + r.result + r.reason


# ============================ 14. fail closed ============================
@as_web_owner
def test_fail_closed_outbox_unavailable(monkeypatch):
    tb = mk()
    monkeypatch.setattr(tb.store, "outbox_claim", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    o = run(tb, reply(tb))
    assert o.status == "refused" and "outbox unavailable" in " ".join(o.reasons) and tb.mail.sent == []
    assert run(tb, note(tb)).status == "done" and len(alerts(tb)) == 1
    assert X.execute(Action(kind="set_pause", origin="owner", args=SetPauseArgs(paused=True)), tb).status == "done"
    assert any(r.decision.startswith("execute:set_pause") for r in tb.store.audit_rows())


# ============================ 15. no `extra` ============================
def test_no_extra_argument_in_src():
    bad = []
    for p in SRC.rglob("*.py"):
        t = p.read_text(encoding="utf-8")
        for m in re.finditer(r"execute\((?:[^()]|\([^()]*\))*?\bextra\s*=", t):
            bad.append(f"{p.relative_to(SRC).as_posix()}: {t[m.start():m.start() + 60]!r}")
    assert bad == []


def test_resume_cancel_uses_store_only(monkeypatch):
    """A fresh process holds nothing but the Store: stored action_json + get_booking + persisted steps."""
    tb = mk()
    b = seed_booking_with_event(tb)
    a = cancel(tb, b)
    tb.store.crash_at = ("store_cancelled", "running")
    with pytest.raises(Crash):
        run(tb, a)
    tb2 = make_toolbox(store=tb.store, cfg=tb.config)  # new toolbox/process: same DB, fresh fakes
    tb2.cal.events = dict(tb.cal.events)
    resume_as_new_process(monkeypatch, tb2)
    tb2.clock.set_now(tb.clock.now() + LEASE + timedelta(minutes=1))
    item = booking_item(id=a.input_id or "x", sender=ADA)  # the original item's sender (the resume re-checks the recipient)
    assert X.execute(a, tb2, ctx=authorised_ctx(tb2, a, item)).status == "done"
    assert tb.store.get_booking(b.id).status == "cancelled"


# ============================ 9 (queue). owner message delivery ============================
def test_deliver_queue_concurrent_and_crash_at_most_once():
    tb, send, _ = make_twilio_toolbox(set_window=False)
    tb.store = FakeOutboxStore(":memory:")
    tb.owner._store = tb.store
    for i in range(3):
        tb.store.queue_owner_message(OwnerQueuedMessage(body=f"msg{i}", created_at=NOW))
    tb.store.set_last_owner_message_at(tb.clock.now())
    ts = [threading.Thread(target=tb.owner.deliver_queue) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(send.bodies) == ["msg0", "msg1", "msg2"], "each queued message exactly once"
    # crash between send and mark: stale `running` is never resent
    tb2, send2, _ = make_twilio_toolbox()
    tb2.store = FakeOutboxStore(":memory:")
    tb2.owner._store = tb2.store
    mid = tb2.store.queue_owner_message(OwnerQueuedMessage(body="once", created_at=NOW))
    tb2.store.outbox_claim(entry(f"ownerq:{mid}"), "dead-process")
    tb2.owner.deliver_queue()
    assert send2.bodies == []


# ============================ registry sanity ============================
def test_waits_registry_names_exist():
    names = {k for k, v in globals().items() if k.startswith("test_") and callable(v)}
    assert set(WAITS) <= names, sorted(set(WAITS) - names)


# ============================ web decide double tap + monitor outbox card ============================
def test_web_decide_double_tap_same_nonce_one_effect_new_nonce_new_message_id(w):
    from fakes import pending_booking_approval
    from test_google_link import BEARER  # noqa: F401
    tb = w.tb
    a1 = pending_booking_approval(tb)
    url = f"/api/app/approvals/{a1}/decide"
    r1 = w.c.post(url, json={"choice": "approve", "nonce": "nonce-aaaa1111"})
    r2 = w.c.post(url, json={"choice": "approve", "nonce": "nonce-aaaa1111"})  # the double tap
    assert r1.status_code == 200 and r2.status_code == 409 and len(tb.mail.sent) == 1
    a2 = pending_booking_approval(tb, message_id="m2", thread_id="t-m2")
    w.c.post(f"/api/app/approvals/{a2}/decide", json={"choice": "reject", "nonce": "nonce-bbbb2222"})
    ids = {e.input_id for e in tb.store.outbox_list()}
    assert f"whatsapp:web:nonce-aaaa1111:decide:{a1}" in ids or any(f"web:nonce-aaaa1111:decide:{a1}" in i for i in ids)
    assert any(f"web:nonce-bbbb2222:decide:{a2}" in i for i in ids)
    assert len(tb.mail.sent) == 1, "no second customer effect"


def test_monitor_outbox_card_renders_stuck_row(monkeypatch):
    from fakes import make_app_client
    tb = make_twilio_toolbox()[0]
    tb.store = SqliteStore(":memory:")
    c = make_app_client(tb, monkeypatch)
    e = entry("k-stuck-0001", status="failed", step="send_confirmation",
              result={"stuck": "send_confirmation"})
    e.kind = "book"
    e.input_id = "m-stuck"
    tb.store.outbox_claim(e, "p1")
    e.status = "failed"
    tb.store.outbox_save(e)
    from fakes import MONITOR_TOKEN
    r = c.get("/monitor", headers={"Authorization": f"Bearer {MONITOR_TOKEN}", "Accept": "application/json"})
    assert r.status_code == 200 and "Outbox: stuck or unconfirmed" in r.text
    assert "m-stuck" in r.text and "stuck at step send_confirmation" in r.text and ">none<" not in r.text.split(
        "Outbox: stuck or unconfirmed")[1].split("</table>")[0]
